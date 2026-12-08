"""Israel tab: breadth, trend and foreign-flow proxies for the Tel Aviv market, an Israeli sentiment index,
sector baskets, RS for the large TASE names, and Israeli macro (FRED/OECD/BIS, with CPI and the BoI rate from macro.py)."""
from __future__ import annotations

import datetime as dt
import json
import math
import re

import numpy as np
import pandas as pd

from . import breadth
from .common import ROOT, merge_series, read_series, today_utc, write_series
from .markets import OHL_FIELDS, _merge_frame, _r, clean_ohl, cmf, metrics, yf_ohlc

CONFIG = ROOT / "config" / "israel.json"
DERIVED = ROOT / "data" / "derived" / "israel.json"
# daily open/high/low/close of the TA-125 stocks (Yahoo symbols as columns), for the candlestick charts
IL_OHLC = {f: ROOT / "data" / "prices" / f"il_{f}.csv" for f in ("open", "high", "low", "close", "volume")}
OHLC_FROM = "2013-01-01"
CHART_YEARS = 10


def load() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _pts(s: pd.Series, nd: int = 4, since: str | None = None) -> dict:
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    if since:
        s = s[s.index >= since]
    return {d: round(float(v), nd) for d, v in s.items()}


def chain(sid: str, s: pd.Series, since: str) -> dict:
    """Rescale a level series that depends on its start date so it continues the stored history."""
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    cur = read_series(sid)
    common = [d for d in s.index if d in cur and d < since] or [d for d in s.index if d in cur]
    if common and s[common[-1]]:
        s = s * (cur[common[-1]] / s[common[-1]])
    return _pts(s[s.index >= since] if cur else s, 5)


def basket(close: pd.DataFrame) -> pd.Series:
    """Equal-weight index of the given stocks (daily rebalanced), from the mean of daily returns."""
    r = close.pct_change(fill_method=None).clip(-0.5, 0.5)
    m = r.mean(axis=1, skipna=True).fillna(0.0)
    return (1 + m).cumprod() * 100


def rolling_pct(s: pd.Series, n: int = 1260, min_n: int = 250) -> pd.Series:
    """Point-in-time percentile (0-100) of each value within the trailing n observations."""
    return s.rolling(n, min_periods=min_n).rank(pct=True) * 100


def composite(series: dict[str, pd.Series], comps: list[str], pols: dict[str, int], min_parts: int = 5) -> pd.Series:
    parts = []
    for c in comps:
        s = series.get(c)
        if s is None or s.dropna().empty:
            continue
        p = rolling_pct(s.dropna())
        parts.append(p if pols.get(c, 1) > 0 else 100 - p)
    if not parts:
        return pd.Series(dtype=float)
    df = pd.concat(parts, axis=1).sort_index()
    df = df.ffill(limit=5)          # weekly gaps / holidays in one input should not drop the day
    ok = df.notna().sum(axis=1) >= min_parts
    return df.mean(axis=1)[ok]


def stock_rows(c: pd.DataFrame, h: pd.DataFrame, lo: pd.DataFrame, info: dict) -> list[dict]:
    """RS (6-month return excluding the last month, percentile within these stocks) and momentum for each stock."""
    from .rs import LOOK, SKIP, rank_rs
    c = c.sort_index()
    if len(c) < 30:
        return []
    r61 = (c.iloc[-1 - SKIP] / c.iloc[-1 - LOOK] - 1) if len(c) > LOOK else pd.Series(np.nan, index=c.columns)
    move = r61.replace([np.inf, -np.inf], np.nan)
    ok = move.notna()
    rs = rank_rs(move[ok]) if ok.any() else pd.Series(dtype=int)
    out = []
    for sym in c.columns:
        s = c[sym].dropna()
        if len(s) < 30:
            continue
        def ret(n):
            return float(s.iloc[-1] / s.iloc[-1 - n] - 1) if len(s) > n else None
        sma50 = s.rolling(50).mean().iloc[-1] if len(s) >= 50 else np.nan
        sma200 = s.rolling(200).mean().iloc[-1] if len(s) >= 200 else np.nan
        hi = s.iloc[-252:].max()
        nm, sec = info.get(sym, (sym, ""))
        out.append({"sym": sym.replace(".TA", ""), "y": sym, "name": nm, "sec": sec, "px": _r(s.iloc[-1], 2),
                    "rs": int(rs[sym]) if sym in rs.index else None, "raw": _r(move.get(sym), 4),
                    "w1": _r(ret(5)), "m1": _r(ret(21)), "m3": _r(ret(63)), "y1": _r(ret(252)),
                    "mom": _r(float(s.iloc[-22] / s.iloc[-253] - 1)) if len(s) > 253 else None,
                    "dd52": _r(float(s.iloc[-1] / hi - 1)),
                    "ma50": _r(float(s.iloc[-1] / sma50 - 1)) if math.isfinite(sma50) else None,
                    "ma200": _r(float(s.iloc[-1] / sma200 - 1)) if math.isfinite(sma200) else None,
                    "date": s.index[-1]})
    return out


def sector_rows(c: pd.DataFrame, info: dict, sec_names: dict, idx: pd.Series | None) -> list[dict]:
    out = []
    for key, name in sec_names.items():
        cols = [s for s in c.columns if info.get(s, ("", ""))[1] == key]
        if not cols:
            continue
        b = basket(c[cols]).dropna()
        if len(b) < 30:
            continue
        def ret(n, s=b):
            return float(s.iloc[-1] / s.iloc[-1 - n] - 1) if len(s) > n else None
        prev_y = b[b.index < f"{b.index[-1][:4]}-01-01"]
        rel = None
        if idx is not None:
            j = pd.concat([b, idx], axis=1, join="inner").dropna()
            if len(j) > 63:
                rel = float((j.iloc[-1, 0] / j.iloc[-64, 0]) / (j.iloc[-1, 1] / j.iloc[-64, 1]) - 1)
        out.append({"key": key, "name": name, "n": len(cols), "w1": _r(ret(5)), "m1": _r(ret(21)), "m3": _r(ret(63)),
                    "y1": _r(ret(252)), "ytd": _r(float(b.iloc[-1] / prev_y.iloc[-1] - 1)) if len(prev_y) else None,
                    "rel3": _r(rel), "spark": [_r(v, 3) for v in (b.iloc[-126:] / b.iloc[-126] * 100).tolist()] if len(b) > 126 else []})
    return out


LONG_WINDOWS = {"3m": 91, "1y": 365}    # calendar days: the long views of the flows (3 months, a year)


def money_flows(c: pd.DataFrame, h: pd.DataFrame, lo: pd.DataFrame, v: pd.DataFrame, info: dict, sec_names: dict,
                px_div: float = 100.0, unit: str = "מיליוני ש\"ח", min_names: int = 40) -> dict:
    """Where money went in TA-125: an estimate from prices and turnover, since TASE publishes no net buying per stock.
    Also used for the S&P 500 (pipeline.usflows: px_div=1, dollars).

    turnover = close x volume / px_div (Yahoo quotes TASE shares in agorot, so / 100 for shekels).
    pressure weight = half the close's position in the day's range (+1 at the high, -1 at the low: Chaikin) and half
    the direction of the close against the previous close (+1 up, -1 down), so a day that gapped down and recovered
    part of it is not counted as full buying. flow = weight x turnover, summed over 5 and 20 sessions and over the last
    3 months and year (calendar), per stock, per sector and for the index; also as a share of the turnover of the same
    window, and against the stock's own history (z: how unusual the last 20 days are compared with the stock's 20-day
    readings of the past six months). For the long views also the index total by week and by month, and each sector's
    pressure by month (share of its turnover)."""
    n = 340     # about 16 months of sessions: a full year, and 13 whole months for the monthly view
    c, h, lo, v = c.iloc[-n:], h.iloc[-n:], lo.iloc[-n:], v.reindex(index=c.index, columns=c.columns).iloc[-n:]
    turn = (c / px_div) * v
    rng = (h - lo).where((h - lo) > 0)
    clv = (((c - lo) - (h - c)) / rng).clip(-1, 1).fillna(0.0)
    w = 0.5 * clv + 0.5 * pd.DataFrame(np.sign(c.diff().values), index=c.index, columns=c.columns).fillna(0.0)
    flow = (w * turn).where(turn > 0)
    r20s = flow.rolling(20, min_periods=15).sum() / turn.rolling(20, min_periods=15).sum()
    asof = dt.date.fromisoformat(str(c.index[-1])[:10])
    # the rows of each window: the last n sessions, or the sessions after a calendar cut-off
    sel = {"5": c.index[-5:], "20": c.index[-20:]}
    sel.update({k: c.index[c.index > (asof - dt.timedelta(days=d)).isoformat()] for k, d in LONG_WINDOWS.items()})
    need = {"5": 2, "20": 10, "3m": 20, "1y": 20}     # fewest sessions with data for a reading
    fsum = {k: flow.loc[ix].sum(min_count=need[k]) for k, ix in sel.items()}
    tsum = {k: turn.loc[ix].sum(min_count=need[k]) for k, ix in sel.items()}
    first = {k: turn.loc[ix].apply(lambda col: col.first_valid_index()) for k, ix in sel.items() if k in LONG_WINDOWS}
    rows = []
    for sym in c.columns:
        t20 = tsum["20"][sym]
        if not (pd.notna(t20) and t20 > 0):
            continue
        t60 = turn[sym].iloc[-60:].mean()
        name, sec = info[sym]
        hist = r20s[sym].dropna()
        z = None
        if len(hist) > 60:
            base = hist.iloc[-130:-20]
            if len(base) > 30 and base.std() > 0:
                z = round(float((hist.iloc[-1] - base.mean()) / base.std()), 2)
        row = {"z20": z, "sym": sym.replace(".TA", ""), "name": name, "sec": sec, "t20": round(t20 / 20 / 1e6, 2),
               "surge": round((tsum["5"][sym] / 5) / t60, 2) if t60 and pd.notna(tsum["5"][sym]) else None}
        for k in sel:
            f, t = fsum[k][sym], tsum[k][sym]
            row["n" + k] = round(f / 1e6, 2) if pd.notna(f) else None
            row["r" + k] = round(f / t, 3) if pd.notna(f) and pd.notna(t) and t > 0 else None
        for k, fv in first.items():   # listed (or with data) only part of the window: say from when
            d0 = fv.get(sym)
            if row["n" + k] is not None and d0 is not None and str(d0) > str(sel[k][min(10, len(sel[k]) - 1)]):
                row["from" + k] = str(d0)[:10]
        rows.append(row)
    ttot = {k: sum(tsum[k][s] for s in c.columns if pd.notna(tsum[k][s]) and pd.notna(fsum[k][s])) for k in sel}
    sectors = []
    for key, nm in sec_names.items():
        mem = [r for r in rows if r["sec"] == key]
        if not mem:
            continue
        syms = [s for s in c.columns if info[s][1] == key and pd.notna(tsum["20"][s])]
        x = {"key": key, "name": nm, "n": len(mem), "t20": round(sum(r["t20"] for r in mem), 1)}
        for k in sel:
            f = sum(fsum[k][s] for s in syms if pd.notna(fsum[k][s]))
            t = sum(tsum[k][s] for s in syms if pd.notna(fsum[k][s]) and pd.notna(tsum[k][s]))
            x["n" + k] = round(f / 1e6, 1)
            x["r" + k] = round(f / t, 3) if t else None
        sectors.append(x)
    daily = flow.sum(axis=1, min_count=min_names) / 1e6
    dturn = turn.sum(axis=1, min_count=min_names) / 1e6
    hist = daily.dropna().iloc[-120:]
    r20 = daily.rolling(20, min_periods=15).sum().reindex(hist.index)
    fin = lambda x: None if x is None or pd.isna(x) else round(float(x), 1)
    tot = {"turn20": fin(dturn.iloc[-20:].mean())}
    for k, ix in sel.items():
        tot["n" + k] = fin(daily.loc[ix].sum(min_count=need[k]))
        tot["r" + k] = round(float(fsum[k].sum() / ttot[k]), 3) if ttot[k] else None
    # the long views: when the pressure came (index total by week and by month) and where (sectors by month)
    dd = daily.dropna()
    di = pd.to_datetime(dd.index)
    wk = dd.groupby(di.to_period("W-SAT")).agg(["sum", "count"])
    wk_last = pd.Series(dd.index, index=di).groupby(di.to_period("W-SAT")).last()
    wk = wk[wk["count"] >= 2].iloc[-14:]
    mo = dd.groupby(di.to_period("M")).agg(["sum", "count"])
    mo = mo[mo["count"] >= 3].iloc[-13:]
    months = [str(p) for p in mo.index]
    mi = pd.to_datetime(flow.index).to_period("M")
    secm = []
    for x in sectors:
        syms = [s for s in c.columns if info[s][1] == x["key"]]
        fm = flow[syms].sum(axis=1, min_count=1).groupby(mi).sum(min_count=1).reindex(mo.index)
        tm = turn[syms].where(flow[syms].notna()).sum(axis=1, min_count=1).groupby(mi).sum(min_count=1).reindex(mo.index)
        secm.append({"key": x["key"], "r": [round(float(f / t), 3) if pd.notna(f) and pd.notna(t) and t > 0 else None for f, t in zip(fm, tm)],
                     "n": [fin(f / 1e6) if pd.notna(f) else None for f in fm]})
    return {"asof": c.index[-1], "unit": unit, "total": tot, "stocks": rows, "sectors": sectors,
            "from": {k: str(ix[0])[:10] if len(ix) else None for k, ix in sel.items()},
            "hist": {"d": list(hist.index), "net": [round(float(x), 1) for x in hist], "r20": [None if pd.isna(x) else round(float(x), 1) for x in r20]},
            "weeks": {"d": [wk_last[p] for p in wk.index], "net": [fin(x) for x in wk["sum"]]},
            "months": {"m": months, "net": [fin(x) for x in mo["sum"]], "secs": secm}}


def vta35(backfill: bool) -> dict[str, float]:
    """VTA35, the Tel Aviv volatility index (implied volatility of TA-35 options, 30 days), from TASE's end-of-day API.
    pType 7 = the last five years (paged by 30), 1 = the last month."""
    import requests
    url = "https://api.tase.co.il/api/index/historyeod"
    hdr = {"Content-Type": "application/json", "Accept": "application/json", "Accept-Language": "he-IL",
           "Origin": "https://market.tase.co.il", "Referer": "https://market.tase.co.il/",
           "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}
    out, s = {}, requests.Session()
    for page in range(1, 50 if backfill else 2):
        r = s.post(url, json={"pType": 7 if backfill else 1, "oId": 598, "pageNum": page, "TotalRec": 1, "lang": "0"}, headers=hdr, timeout=30)
        r.raise_for_status()
        items = (r.json() or {}).get("Items") or []
        if not items:
            break
        for x in items:
            d = re.sub(r"\D", "", str(x.get("TradeDate") or ""))
            v = x.get("CloseRate")
            if len(d) == 8 and v:
                out[f"{d[4:]}-{d[2:4]}-{d[:2]}"] = round(float(v), 2)
    return out


def _monthly_mean(pts: dict) -> pd.Series:
    s = pd.Series(pts, dtype=float)
    if s.empty:
        return s
    s.index = pd.to_datetime(s.index)
    m = s.resample("MS").mean()
    m.index = m.index.strftime("%Y-%m-%d")
    return m


UNIT_JUMP = 30   # a one-day move of more than x30 (or under 1/30) is a change of quoting unit, never a real move


def fix_units(bars: dict) -> list[str]:
    """Yahoo quotes some TASE stocks in shekels for part of their history and in agorot for the rest, so the series
    jumps x100 on the day the unit changes (seen in 11.2026 on CYBR, RATI, ISRA, NVPT, RPOL, NXSN, AMRM and AMPA).
    Rescale open/high/low/close before each such jump to the unit of the latest data, in place (volume is a share
    count and is left alone). An unadjusted reverse split would be rescaled the same way, which is also right.
    Returns the symbols that were fixed."""
    c = bars.get("close")
    if c is None or c.empty:
        return []
    fixed = []
    for sym in c.columns:
        s = c[sym].dropna()
        if len(s) < 2:
            continue
        r = (s / s.shift(1)).iloc[1:]
        jumps = r[(r > UNIT_JUMP) | (r < 1 / UNIT_JUMP)]
        if jumps.empty:
            continue
        factor = pd.Series(1.0, index=c.index)
        for d, x in jumps.items():
            factor[factor.index < d] *= 10.0 ** round(math.log10(x))
        for k in ("open", "high", "low", "close"):
            if k in bars and bars[k] is not None and sym in bars[k].columns:
                bars[k][sym] = bars[k][sym] * factor.reindex(bars[k].index).fillna(1.0)
        fixed.append(sym)
    return fixed


def drop_spikes(bars: dict) -> int:
    """Yahoo's old TASE data has single-day bad ticks (e.g. TSEM at ~1,060 agorot on days between ~5,000 and ~8,000 in
    2013-2017): a close at least x2 away from both neighbours, in the same direction, while the neighbours are within
    30% of each other. Such a day is blanked (open/high/low/close), in place. Returns how many days were blanked."""
    c = bars.get("close")
    if c is None or c.empty:
        return 0
    n = 0
    for sym in c.columns:
        s = c[sym].dropna()
        if len(s) < 3:
            continue
        a, b, ab = s / s.shift(1), s.shift(-1) / s, s.shift(-1) / s.shift(1)
        bad = (((a < 0.5) & (b > 2)) | ((a > 2) & (b < 0.5))) & (ab > 1 / 1.3) & (ab < 1.3)
        days = list(bad[bad].index)
        if days:
            for k in ("open", "high", "low", "close"):
                if k in bars and bars[k] is not None and sym in bars[k].columns:
                    bars[k].loc[bars[k].index.isin(days), sym] = np.nan
            n += len(days)
    return n


def read_ohlc() -> dict[str, pd.DataFrame]:
    out = {}
    for f, p in IL_OHLC.items():
        df = pd.read_csv(p, index_col=0) if p.exists() else pd.DataFrame()
        df.index = df.index.astype(str)
        out[f] = df.sort_index()
    return out


def store_ohlc(bars: dict, syms: list[str], keep: set[str]) -> str:
    """Merge this run's bars into data/prices/il_*.csv. A stock that is not stored yet (all of them the first time)
    gets its whole history from OHLC_FROM once. Bars whose open/high/low do not enclose the close are dropped (the
    chart then draws that day from the close), as for the indices. Columns of stocks no longer configured are removed."""
    cur = read_ohlc()
    have = set(cur["close"].columns) if len(cur["close"]) >= 250 else set()
    new = [s for s in syms if s not in have]
    vnew = [s for s in syms if s not in set(cur["volume"].columns)]          # volume was added later (11.2026)
    frames = []
    if new or vnew:
        full = yf_ohlc(sorted(set(new) | set(vnew)), OHLC_FROM)
        if full and not full["close"].empty:
            fix_units(full)
            drop_spikes(full)
            frames.append(full)
    frames.append({f: bars[f].reindex(columns=[s for s in syms if s in bars[f].columns]) for f in IL_OHLC})   # newest wins
    out = {}
    for f in IL_OHLC:
        df = cur[f]
        for fr in frames:
            df = _merge_frame(df, fr.get(f))
        out[f] = df
    fix_units(out)
    spikes = drop_spikes(out)
    close = out["close"][[c for c in out["close"].columns if c in keep]].dropna(how="all").sort_index()
    ohl = clean_ohl({f: out[f] for f in OHL_FIELDS}, close)
    for f, df in (("close", close), *ohl.items(), ("volume", out["volume"])):
        df = df.reindex(columns=close.columns).dropna(how="all")
        df.index.name = "date"
        IL_OHLC[f].parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(IL_OHLC[f], float_format="%.6g")
    return f"נרות: {close.shape[1]} מניות עד {close.index[-1]}" + (f", היסטוריה מלאה ל-{len(new)} חדשות" if new else "") + \
        (f", ווליום היסטורי ל-{len(vnew)}" if vnew and not new else "") + \
        (f", {spikes} ימים עם ציטוט שגוי הוסרו" if spikes else "")


def chart_payloads(years: int = CHART_YEARS) -> tuple[dict, dict]:
    """For each stock in the current table: its candles (data/ohlc/<symbol>.json; the closes are included because these
    stocks are not in prices.json) and the chart header (the same metrics as the indices, plus RS and CMF)."""
    ohl = read_ohlc()
    close = ohl["close"]
    tables = json.loads(DERIVED.read_text(encoding="utf-8")) if DERIVED.exists() else {}
    if close.empty or not tables.get("stocks"):
        return {}, {}
    names = tables.get("sectorNames", {})
    start = (today_utc() - dt.timedelta(days=int(365.25 * years))).isoformat()
    epoch = dt.date(1970, 1, 1)
    num = lambda x: None if x is None or not np.isfinite(x) else float(f"{x:.6g}")
    files, items = {}, {}
    for r in tables["stocks"]:
        y = r.get("y")
        if not y or y not in close.columns:
            continue
        s = close[y].dropna()
        if len(s) < 30:
            continue
        m = metrics(s)
        m.pop("spark", None)
        items[y] = {**m, "sym": y, "name": r["name"], "desc": names.get(r["sec"], "") + " · שער באגורות", "il": True, "ta": r["sym"],
                    **({"rs": {"rs": r["rs"], "ret61": r.get("raw")}} if r.get("rs") is not None else {}),
                    **({"cmf": {"cmf": r["cmf"]}} if r.get("cmf") is not None else {})}
        w = s[s.index >= start]
        o, h, lo = (ohl[f][y].reindex(w.index) if y in ohl[f].columns else pd.Series(np.nan, index=w.index) for f in OHL_FIELDS)
        files[y] = {"sym": y, "t": [(dt.date.fromisoformat(d) - epoch).days for d in w.index], "c": [num(x) for x in w.values],
                    "o": [num(x) for x in o.values], "h": [num(x) for x in h.values], "l": [num(x) for x in lo.values]}
        vv = ohl["volume"][y].reindex(w.index) if y in ohl["volume"].columns else None
        if vv is not None and vv.notna().sum() >= 20:
            files[y]["vol"] = [num(x) for x in vv.values]
    return files, items


def run(px: pd.DataFrame) -> tuple[dict, dict, str]:
    """Returns ({series id: points}, payload for the site, status message)."""
    cfg = load()
    entries = [(alts.split("|"), n, k) for alts, n, k in cfg["stocks"]]
    cands = [a for alts, _, _ in entries for a in alts]
    prev = json.loads(DERIVED.read_text(encoding="utf-8")) if DERIVED.exists() else {}
    new_universe = prev.get("version") != cfg.get("version")
    backfill = new_universe or min(len(read_series("il_pct200")), len(read_series("il_ew_rel3"))) < 500
    start = "2013-01-01" if backfill else (today_utc() - dt.timedelta(days=520)).isoformat()
    bars = yf_ohlc(cands, start)
    if not bars or bars["close"].empty:
        raise ValueError("no TASE prices")
    unit_fixed = fix_units(bars)
    drop_spikes(bars)
    allc = bars["close"].dropna(axis=1, how="all")
    info, chosen, missing = {}, [], []
    for alts, n, k in entries:     # first alternative with recent data wins
        got = next((a for a in alts if a in allc.columns and allc[a].iloc[-30:].notna().sum() >= 10), None)
        if got:
            info[got] = (n, k)
            chosen.append(got)
        else:
            missing.append(alts[0])
    c = allc[chosen]
    # a partial newest row (some names not yet updated) would skew the counts
    if len(c) > 2 and c.iloc[-1].notna().sum() < 0.8 * c.iloc[-2].notna().sum():
        c = c.iloc[:-1]
    h = bars["high"].reindex(index=c.index, columns=c.columns)
    lo = bars["low"].reindex(index=c.index, columns=c.columns)
    keep_from = c.index[0] if backfill else c.index[-15]
    out = {}
    if new_universe:
        # a different list of stocks: rebuild the stock-based series from scratch rather than mix universes
        from .common import SERIES_DIR
        for sid in ("il_pct50", "il_pct200", "il_adr10", "il_hl", "il_mco", "il_mcsi", "il_ew_rel3", "il_banks_rel3", "il_sent"):
            (SERIES_DIR / f"{sid}.csv").unlink(missing_ok=True)
    # breadth by stock count, as for the S&P 500, over the names that traded on each day (at least 40)
    b = breadth.compute(c, min_cover=min(0.9, 40 / max(40, c.shape[1])))
    for src, dst, nd in (("sp_pct50", "il_pct50", 1), ("sp_pct200", "il_pct200", 1), ("sp_adr10", "il_adr10", 3),
                         ("sp_hl", "il_hl", 2), ("sp_mco", "il_mco", 1)):
        s = b[src].dropna()
        warm = c.index[min(120, len(c.index) - 1)] if src == "sp_mco" else keep_from
        out[dst] = _pts(s[s.index >= max(keep_from, warm)], nd)
    # trend, risk appetite and foreign-flow proxies
    idx = px[cfg["index"]].dropna() if cfg["index"] in px.columns else None
    ta35 = px[cfg["ta35"]].dropna() if cfg["ta35"] in px.columns else None
    ew = basket(c)
    banks = basket(c[[s for s in c.columns if info[s][1] == "banks"]])
    if idx is not None:
        # 3-month relative performance: today's large names are yesterday's winners, so the ratio's level drifts up;
        # its 3-month change does not
        for sid, bk in (("il_ew_rel3", ew), ("il_banks_rel3", banks)):
            j = pd.concat([bk, idx], axis=1, join="inner").dropna()
            ratio = j.iloc[:, 0] / j.iloc[:, 1]
            out[sid] = _pts((ratio / ratio.shift(63) - 1) * 100, 2, keep_from)
    if ta35 is not None:
        out["ta35_px"] = _pts(ta35, 2)       # the benchmark for the Israeli indicators' charts and level statistics
        out["ta35_ma200"] = _pts((ta35 / ta35.rolling(200).mean() - 1) * 100, 2)
        out["ta35_rv20"] = _pts(np.log(ta35).diff().rolling(20).std() * math.sqrt(252) * 100, 2)
    ext = yf_ohlc([cfg["eis"], cfg["eurils"]], "2013-01-01" if len(read_series("eis_cmf")) < 500 else (today_utc() - dt.timedelta(days=90)).isoformat())
    if ext and cfg["eis"] in ext["close"].columns:
        e = cfg["eis"]
        out["eis_cmf"] = _pts(cmf(ext["high"][e], ext["low"][e], ext["close"][e], ext["volume"][e]), 4)
    if ext and cfg["eurils"] in ext["close"].columns:
        out["eurils"] = _pts(ext["close"][cfg["eurils"]], 4)
    if cfg["eis"] in px.columns and cfg["spy"] in px.columns:
        j = pd.concat([px[cfg["eis"]], px[cfg["spy"]]], axis=1, join="inner").dropna()
        out["eis_rel"] = _pts(j.iloc[:, 0] / j.iloc[:, 1], 5)
    if cfg["usdils"] in px.columns:
        fx = px[cfg["usdils"]].dropna()
        out["usdils"] = _pts(fx, 4)
        out["usdils_dev"] = _pts((fx / fx.rolling(200).mean() - 1) * 100, 2)
        if ta35 is not None:
            j = pd.concat([ta35, fx], axis=1, join="inner").dropna()
            out["ta35_usd"] = _pts(j.iloc[:, 0] / j.iloc[:, 1], 2)
    # macro: FRED / OECD / BIS
    from .macro import fred_series
    errs = []
    try:
        v = vta35(len(read_series("vta35")) < 500)
        if v:
            out["vta35"] = v
    except Exception as e:
        errs.append(f"VTA35: {type(e).__name__} {str(e)[:60]}")
    for sid, code in cfg["fred"].items():
        try:
            pts = fred_series(code)
            s = pd.Series(pts).sort_index()
            if sid == "il_house":
                s.index = pd.to_datetime(s.index)
                s = (s / s.shift(4) - 1) * 100
                s.index = s.index.strftime("%Y-%m-%d")
                out["il_house_yoy"] = _pts(s, 2, "1995-01-01")
            else:
                out[sid] = _pts(s, 3, "1995-01-01")
        except Exception as e:
            errs.append(f"{sid}: {str(e)[:60]}")
    il10 = {**read_series("il_10y"), **out.get("il_10y", {})}
    us10 = _monthly_mean(read_series("ust10y"))
    if il10 and len(us10):
        a = pd.Series(il10)
        out["il_spread"] = _pts((a - us10.reindex(a.index)).dropna(), 3)
    boi = read_series("boi_rate")
    cpi = read_series("il_cpi_yoy")
    if boi and cpi:
        r = pd.Series(boi).sort_index()
        r.index = pd.to_datetime(r.index)
        rm = r.resample("MS").last().ffill()
        rm.index = rm.index.strftime("%Y-%m-%d")
        cp = pd.Series(cpi)
        out["il_real_rate"] = _pts((rm.reindex(cp.index) - cp).dropna(), 3)
    # payload: stocks and sectors (computed from this run's bars; RS needs the daily range)
    payload = {"asof": c.index[-1], "n": int(c.shape[1]), "listed": len(entries), "missing": missing, "version": cfg.get("version"),
               "stocks": stock_rows(c.iloc[-300:], h.iloc[-300:], lo.iloc[-300:], {s: (info[s][0], info[s][1]) for s in c.columns}),
               "sectors": sector_rows(c.iloc[-300:], info, cfg["sectors"], idx[idx.index >= c.index[-min(300, len(c))]] if idx is not None else None),
               "sectorNames": cfg["sectors"]}
    try:
        vol = bars.get("volume")
        if vol is not None and not vol.empty:
            payload["flows"] = money_flows(c, h, lo, vol, info, cfg["sectors"])
    except Exception as e:     # the flows are an extra: never fail the Israel step for them
        errs.append(f"זרימות כסף: {type(e).__name__}")
    try:                       # Chaikin Money Flow (20) of each stock, for the chart's header
        vol = bars.get("volume")
        for r in payload["stocks"]:
            y = r["y"]
            if vol is not None and y in vol.columns:
                x = cmf(h[y], lo[y], c[y], vol[y].reindex(c.index))
                r["cmf"] = _r(float(x.iloc[-1]), 3) if len(x) else None
    except Exception as e:
        errs.append(f"CMF: {type(e).__name__}")
    try:                       # the candles, kept in data/prices/il_*.csv (a full history once for each new stock)
        errs.append(store_ohlc(bars, chosen, set(cands)))
    except Exception as e:
        errs.append(f"נרות: {type(e).__name__} {str(e)[:60]}")
    try:                       # actual institutional buying and selling in the TA-35 stocks (Funder)
        from . import ilinst
        names = {n: a.split("|")[0].replace(".TA", "") for a, n, k in cfg["stocks"]}
        store, note = ilinst.run(names)
        turn = {r["sym"]: r["t20"] for r in (payload.get("flows") or {}).get("stocks", [])}
        payload["inst"] = ilinst.payload(store, turn)
        payload["inst"]["sec"] = {r["sym"]: r["sec"] for r in payload["stocks"]}
        errs.append("מוסדיים: " + note)
    except Exception as e:
        errs.append(f"מוסדיים (פאנדר): {type(e).__name__} {str(e)[:60]}")
    if unit_fixed:
        errs.append(f"תוקנה קפיצת יחידות (שקל/אגורה) ב-{', '.join(x.replace('.TA', '') for x in unit_fixed[:10])}")
    msg = f"{c.shape[1]}/{len(entries)} מניות ת\"א 125{' · השלמת היסטוריה' if backfill else ''}" + (f" · חסרות: {', '.join(m.replace('.TA', '') for m in missing[:10])}" if missing else "") + \
          (f" · {'; '.join(errs)}" if errs else "")
    return out, payload, msg


def finish() -> None:
    """Summation index and the Israeli sentiment composite, recomputed from the stored series."""
    cfg = load()
    mco = read_series("il_mco")
    if mco:
        tot, s = 0.0, {}
        for d in sorted(mco):
            tot += mco[d]
            s[d] = round(tot, 1)
        write_series("il_mcsi", s)
    pols = {x["id"]: x.get("pol", 1) for x in cfg["series"]}
    ser = {}
    for cid in cfg["components"]:
        pts = read_series(cid)
        if pts:
            ser[cid] = pd.Series(pts).sort_index()
    comp = composite(ser, cfg["components"], pols)
    if len(comp):
        write_series("il_sent", {d: round(float(v), 2) for d, v in comp.items()})


def indicator_defs(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load()
    src = {"il_10y": ("FRED · OECD", "https://fred.stlouisfed.org/series/" + cfg["fred"]["il_10y"]),
           "il_unemp": ("FRED · OECD", "https://fred.stlouisfed.org/series/" + cfg["fred"]["il_unemp"]),
           "il_house_yoy": ("FRED · BIS", "https://fred.stlouisfed.org/series/" + cfg["fred"]["il_house"]),
           "il_spread": ("FRED, חישוב", "https://fred.stlouisfed.org/series/" + cfg["fred"]["il_10y"]),
           "il_real_rate": ("בנק ישראל והלמ\"ס, חישוב", "https://www.boi.org.il/"),
           "eis_cmf": ("Yahoo Finance · EIS", "https://www.ishares.com/us/products/239681/"),
           "eis_rel": ("Yahoo Finance", "https://www.ishares.com/us/products/239681/")}
    out = []
    for i, s in enumerate(cfg["series"]):
        sname, surl = src.get(s["id"], (s.get("src") or "מחושב ממחירי מניות ת\"א ומדדי ת\"א (Yahoo Finance)", s.get("srcUrl") or "https://market.tase.co.il/"))
        out.append({"id": s["id"], "order": 950 + i, "group": "il_" + s["sec"], "tab": "israel", "name": s["name"], "short": s.get("short", ""),
                    "freq": s.get("freq", "d"), "pol": s.get("pol", 0), "dec": s.get("dec", 2), "unit": s.get("unit", ""), "pin": False, "comp": False,
                    "auto": True, "src": sname, "srcUrl": surl, "desc": s.get("desc", ""), **({"staleDays": s["stale"]} if s.get("stale") else {}),
                    **({"chg": "pt"} if s.get("unit") == "%" else {}),
                    **{k: s[k] for k in ("sig", "refs", "nopct", "chg", "note") if k in s}})
    return out


def site_payload() -> dict:
    """Stored Israeli series plus the stock and sector tables, for data/israel.json."""
    cfg = load()
    epoch = dt.date(1970, 1, 1)
    ser = {}
    for s in cfg["series"] + [{"id": "ta35_px", "freq": "d"}]:
        pts = read_series(s["id"])
        if not pts:
            continue
        ks = sorted(pts)
        if s.get("freq") == "d" and len(ks) > 900 and s["id"] != "ta35_px":   # the benchmark stays daily: forward returns count sessions
            cut = (dt.date.fromisoformat(ks[-1]) - dt.timedelta(days=3 * 365)).isoformat()
            old = pd.Series({k: pts[k] for k in ks if k < cut})
            if len(old):
                keep = set(old.groupby(pd.to_datetime(old.index).to_period("W")).apply(lambda x: x.index[-1]))
                ks = [k for k in ks if k >= cut or k in keep]
        ser[s["id"]] = {"t": [(dt.date.fromisoformat(k) - epoch).days for k in ks], "v": [pts[k] for k in ks]}
    tables = json.loads(DERIVED.read_text(encoding="utf-8")) if DERIVED.exists() else {}
    models = ROOT / "data" / "derived" / "il_models.json"   # Forte's Israeli fair value and macro risk index (ilmacro.py)
    if models.exists():
        tables["models"] = json.loads(models.read_text(encoding="utf-8"))
    return {"series": ser, **tables, "components": cfg["components"], "reuse": cfg.get("reuse", {})}
