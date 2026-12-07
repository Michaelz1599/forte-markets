"""Prices (Yahoo Finance via yfinance) and the Leading Indices / factor analytics."""
from __future__ import annotations

import datetime as dt
import json
import math

import numpy as np
import pandas as pd

from .common import PRICES_CSV, ROOT, apply_cutoff, cutoff_date, iso, today_utc

UNIVERSE = ROOT / "config" / "universe.json"
BACKFILL_START = "2013-01-01"


def load_universe() -> dict:
    return json.loads(UNIVERSE.read_text(encoding="utf-8"))


def all_symbols(u: dict) -> list[str]:
    """Every Yahoo symbol to download: group items, hidden helpers, the members of equal-weight baskets."""
    seen, out = set(), []

    def add(sym):
        if sym not in seen:
            seen.add(sym); out.append(sym)
    for g in u["groups"]:
        for it in g["items"]:
            for m in it.get("basket", []):
                add(m)
            if not it.get("basket"):
                add(it["sym"])
    for it in u.get("hidden", []):
        add(it["sym"])
    for sym in u.get("highs", []):
        add(sym)
    return out


def basket_index(px: pd.DataFrame, members: list[str], min_n: int = 3) -> pd.Series:
    """Equal-weight basket rebalanced daily (average of the members' daily returns), 100 at the start.
    Members join from their first close, so a newly listed stock enters the average when it starts trading."""
    cols = [m for m in members if m in px.columns]
    if len(cols) < min_n:
        return pd.Series(dtype=float)
    p = px[cols].dropna(how="all")
    r = p.pct_change(fill_method=None).clip(-0.6, 1.5)
    m = r.mean(axis=1).where(r.notna().sum(axis=1) >= min_n)
    first = m.first_valid_index()
    if first is None:
        return pd.Series(dtype=float)
    m = m.loc[first:].fillna(0.0)
    return ((1 + m).cumprod() * 100).reindex(px.index)


def member_closes(px: pd.DataFrame, members: list[str]) -> pd.DataFrame:
    """The members' closes, with Yahoo's TASE quirks removed from Tel Aviv listings: a jump of the quoting unit
    (shekels / agorot) and one-day bad ticks (israel.fix_units, israel.drop_spikes). Others are left as they are."""
    c = px[[m for m in members if m in px.columns]]
    ta = [m for m in c.columns if m.endswith(".TA")]
    if ta:
        from .israel import drop_spikes, fix_units
        bars = {"close": c[ta].copy()}
        fix_units(bars)
        drop_spikes(bars)
        c = c.copy()
        c[ta] = bars["close"]
    return c


def with_baskets(px: pd.DataFrame, u: dict) -> pd.DataFrame:
    """The price table plus one column per basket item ("B:..."), computed from the members' closes."""
    if px.empty:
        return px
    px = px.copy()
    for g in u["groups"]:
        for it in g["items"]:
            if it.get("basket"):
                b = basket_index(member_closes(px, it["basket"]), it["basket"]).reindex(px.index)
                if b.notna().sum() > 60:
                    px[it["sym"]] = b
    return px


def basket_ohl(px: pd.DataFrame, ohl: dict[str, pd.DataFrame], sym: str, members: list[str]) -> dict[str, pd.Series]:
    """Open, high and low of an equal-weight basket, in the same terms as its close (basket_index): each day starts
    from the previous level, and the open / high / low are that level times the members' average open / high / low
    relative to their own previous close. Members without a valid bar that day count with their close, so the high is
    never below the close or the open and the low never above them. Empty when the members have no candles."""
    c = member_closes(px, members)
    have = [m for m in c.columns if all(m in ohl[f].columns for f in OHL_FIELDS)]
    if sym not in px.columns or len(have) < 3:
        return {}
    c = c.dropna(how="all")
    prev = c.shift(1)          # the previous day with any member's close, as in basket_index
    rel_c = c / prev
    rel = {}
    for f in OHL_FIELDS:       # a member without candles counts with its close (reindex leaves it empty)
        x = ohl[f].reindex(index=c.index, columns=c.columns) / prev
        rel[f] = x.where((x > 0.4) & (x < 2.5))      # a unit change or a bad tick: use the close instead
    o = rel["open"].fillna(rel_c)
    h = pd.concat([rel["high"].fillna(rel_c), o, rel_c]).groupby(level=0).max().reindex(c.index)
    lo = pd.concat([rel["low"].fillna(rel_c), o, rel_c]).groupby(level=0).min().reindex(c.index)
    ok = rel_c.notna() & (rel_c > 0.4) & (rel_c < 2.5)
    lvl = px[sym].reindex(c.index).ffill().shift(1)
    n_ok = ok.sum(axis=1)
    out = {}
    for f, x in (("open", o), ("high", h), ("low", lo)):
        out[f] = (lvl * x.where(ok).mean(axis=1)).where(n_ok >= 3)
    close = px[sym].reindex(c.index)      # the close counts members differently on a rare extreme day: keep it inside
    out["high"] = pd.concat([out["high"], out["open"], close], axis=1).max(axis=1, skipna=False)
    out["low"] = pd.concat([out["low"], out["open"], close], axis=1).min(axis=1, skipna=False)
    return out


ATH_JSON = ROOT / "data" / "derived" / "ath.json"


def update_ath(u: dict, px: pd.DataFrame) -> dict:
    """All-time closing highs of the distance-from-high symbols: full Yahoo history once per symbol, then kept
    current from the daily closes. {sym: {"ath": value, "date": "YYYY-MM-DD", "from": first date}}."""
    cur = json.loads(ATH_JSON.read_text(encoding="utf-8")) if ATH_JSON.exists() else {}
    new = [s for s in u.get("highs", []) if s not in cur]
    if new:
        full = yf_close(new, "1970-01-01")
        for s in new:
            if s in full.columns and full[s].notna().sum() > 60:
                x = full[s].dropna()
                cur[s] = {"ath": float(x.max()), "date": x.idxmax(), "from": x.index[0]}
    for s, rec in cur.items():
        if s in px.columns and px[s].notna().any():
            x = px[s].dropna()
            if float(x.max()) > rec["ath"]:
                rec.update(ath=float(x.max()), date=x.idxmax())
    ATH_JSON.parent.mkdir(parents=True, exist_ok=True)
    ATH_JSON.write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")
    return cur


def highs_payload(px: pd.DataFrame, u: dict, ath: dict | None = None) -> list[dict]:
    """Distance from the 52-week high and from the all-time closing high (full history when known, else since 2013)."""
    ath = ath if ath is not None else (json.loads(ATH_JSON.read_text(encoding="utf-8")) if ATH_JSON.exists() else {})
    names = {it["sym"]: it["name"] for g in u["groups"] for it in g["items"]}
    names.update({it["sym"]: it["name"] for it in u.get("hidden", []) if it["sym"] not in names})
    out = []
    for sym in u.get("highs", []):
        if sym not in px.columns:
            continue
        s = px[sym].dropna()
        if len(s) < 60:
            continue
        last = float(s.iloc[-1])
        w = s.iloc[-252:]
        a = ath.get(sym)
        ath_v, ath_d, first = (a["ath"], a["date"], a["from"]) if a and a["ath"] >= float(s.max()) else (float(s.max()), s.idxmax(), s.index[0])
        prev_year = s[s.index < f"{s.index[-1][:4]}-01-01"]
        out.append({"sym": sym, "name": names.get(sym, sym), "last": _r(last, 6), "date": s.index[-1],
                    "dd52": _r(last / float(w.max()) - 1), "hi52Date": w.idxmax(),
                    "ddAth": _r(last / ath_v - 1), "athDate": ath_d, "ath": _r(ath_v, 6),
                    "sinceAth": int((dt.date.fromisoformat(s.index[-1]) - dt.date.fromisoformat(ath_d)).days), "from": first,
                    "ytd": _r(last / float(prev_year.iloc[-1]) - 1) if len(prev_year) else None,
                    "m1": _r(_ret(s, 21))})
    return out


# --------------------------------------------------------------------------- price store
def read_prices() -> pd.DataFrame:
    if not PRICES_CSV.exists():
        return pd.DataFrame()
    df = pd.read_csv(PRICES_CSV, index_col=0)
    df.index = df.index.astype(str)
    return df.sort_index()


# Open / high / low of the same instruments, one CSV per field next to close.csv, for the candlestick charts.
OHL_FIELDS = ("open", "high", "low")


def ohl_csv(field: str):
    return PRICES_CSV.parent / f"{field}.csv"


# Daily volume (shares or contracts) of the same instruments, for the volume bars under the candles. A column is kept
# even when Yahoo has no volume for it (indices such as ^VIX), so its history is not downloaded again every run.
def vol_csv():
    return PRICES_CSV.parent / "volume.csv"


def read_volume() -> pd.DataFrame:
    if not vol_csv().exists():
        return pd.DataFrame()
    df = pd.read_csv(vol_csv(), index_col=0)
    df.index = df.index.astype(str)
    return df.sort_index()


def write_volume(df: pd.DataFrame, cols: list[str]) -> None:
    df = df[[c for c in cols if c in df.columns]].sort_index()
    df.index.name = "date"
    vol_csv().parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(vol_csv(), float_format="%.6g")


def read_ohl() -> dict[str, pd.DataFrame]:
    out = {}
    for f in OHL_FIELDS:
        p = ohl_csv(f)
        if p.exists():
            df = pd.read_csv(p, index_col=0)
            df.index = df.index.astype(str)
            out[f] = df.sort_index()
        else:
            out[f] = pd.DataFrame()
    return out


def _merge_frame(cur: pd.DataFrame, f: pd.DataFrame) -> pd.DataFrame:
    if f is None or f.empty:
        return cur
    out = cur.reindex(cur.index.union(f.index)) if not cur.empty else pd.DataFrame(index=f.index)
    for c in f.columns:
        if c not in out.columns:
            out[c] = np.nan
        vals = f[c].dropna()
        out.loc[vals.index, c] = vals.values
    return out


def clean_ohl(ohl: dict[str, pd.DataFrame], close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Keep a bar only where open, high and low all exist and enclose the close (Yahoo has odd rows,
    such as an index quoted with high = low = close, or a stale open); otherwise the chart draws that
    day from the closes alone."""
    cols = [c for c in close.columns if all(c in ohl[f].columns for f in OHL_FIELDS)]
    if not cols:
        return {f: pd.DataFrame(index=close.index) for f in OHL_FIELDS}
    idx = close.index
    o, h, l = (ohl[f].reindex(index=idx, columns=cols) for f in OHL_FIELDS)
    c = close.reindex(columns=cols)
    tol = 1e-6
    ok = o.notna() & h.notna() & l.notna() & c.notna() & (h >= l) \
        & (h >= c * (1 - tol)) & (l <= c * (1 + tol)) & (h >= o * (1 - tol)) & (l <= o * (1 + tol)) & (h > l)
    return {"open": o.where(ok), "high": h.where(ok), "low": l.where(ok)}


def write_ohl(ohl: dict[str, pd.DataFrame], cols: list[str]) -> None:
    for f in OHL_FIELDS:
        df = ohl.get(f)
        if df is None or df.empty:
            continue
        df = df[[c for c in cols if c in df.columns]].dropna(how="all").sort_index()
        df.index.name = "date"
        ohl_csv(f).parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(ohl_csv(f), float_format="%.6g")


def write_prices(df: pd.DataFrame) -> None:
    PRICES_CSV.parent.mkdir(parents=True, exist_ok=True)
    df = df.sort_index()
    df.index.name = "date"
    df.to_csv(PRICES_CSV, float_format="%.6g")


def _yf_field(raw: pd.DataFrame, field: str, symbols: list[str]) -> pd.DataFrame:
    f = raw[field] if isinstance(raw.columns, pd.MultiIndex) else raw[[field]].rename(columns={field: symbols[0]})
    idx = pd.to_datetime(f.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    f = f.copy()
    f.index = idx.strftime("%Y-%m-%d")
    f = f.apply(pd.to_numeric, errors="coerce")
    f = f.where(f > 0)
    return apply_cutoff(f)


def yf_ohlc(symbols: list[str], start: str) -> dict[str, pd.DataFrame]:
    """Daily open, high, low, close and volume (split-adjusted, not dividend-adjusted), date-string-indexed."""
    import yfinance as yf
    if not symbols:
        return {}
    raw = yf.download(symbols, start=start, auto_adjust=False, actions=False, progress=False,
                      threads=True, group_by="column", multi_level_index=True, timeout=30)
    if raw is None or raw.empty:
        return {}
    close = _yf_field(raw, "Close", symbols).dropna(how="all")
    out = {"close": close}
    for k, f in (("open", "Open"), ("high", "High"), ("low", "Low"), ("volume", "Volume")):
        try:
            out[k] = _yf_field(raw, f, symbols).reindex(index=close.index, columns=close.columns)
        except KeyError:
            out[k] = pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
    return out


def cmf(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series, n: int = 20) -> pd.Series:
    """Chaikin Money Flow: the n-day sum of money-flow volume over the n-day sum of volume, -1..+1.
    Money-flow multiplier = ((C - L) - (H - C)) / (H - L): +1 closing at the high, -1 at the low."""
    j = pd.concat([high, low, close, volume], axis=1, keys=["h", "l", "c", "v"]).dropna()
    j = j[(j["v"] > 0) & (j["h"] >= j["l"])]
    rng = (j["h"] - j["l"]).replace(0, np.nan)
    mfm = (((j["c"] - j["l"]) - (j["h"] - j["c"])) / rng).fillna(0.0)
    mfv = mfm * j["v"]
    out = mfv.rolling(n, min_periods=n).sum() / j["v"].rolling(n, min_periods=n).sum()
    return out.dropna()


def yf_close(symbols: list[str], start: str) -> pd.DataFrame:
    """Daily closes (split-adjusted, not dividend-adjusted) as a date-string-indexed frame."""
    return yf_ohlc(symbols, start).get("close", pd.DataFrame())


def etf_ohlc(u: dict, days: int = 150) -> dict[str, pd.DataFrame]:
    """Recent daily bars (with volume) of every instrument in the universe: RS for the ETFs, money flow for all."""
    syms = all_symbols(u)
    return yf_ohlc(syms, (today_utc() - dt.timedelta(days=days)).isoformat())


def cmf_payload(bars: dict[str, pd.DataFrame], n: int = 20) -> dict:
    """Current Chaikin Money Flow of each instrument with real volume, and its value a week earlier."""
    out = {}
    if not bars or "volume" not in bars:
        return out
    for sym in bars["close"].columns:
        v = bars["volume"][sym]
        if v.dropna().gt(0).sum() < n + 5:
            continue          # indices and FX pairs without volume
        s = cmf(bars["high"][sym], bars["low"][sym], bars["close"][sym], v, n)
        if len(s) < 6:
            continue
        out[sym] = {"cmf": _r(s.iloc[-1], 3), "cmf5": _r(s.iloc[-6], 3), "date": s.index[-1]}
    return out


def spy_cmf(cur: dict, sym: str = "SPY") -> dict:
    """Daily Chaikin Money Flow (20) of the S&P 500 (SPY) for the sentiment board, with history."""
    start = "2005-01-01" if len(cur) < 1000 else (dt.date.fromisoformat(max(cur)) - dt.timedelta(days=60)).isoformat()
    b = yf_ohlc([sym], start)
    if not b:
        return {}
    s = cmf(b["high"][sym], b["low"][sym], b["close"][sym], b["volume"][sym])
    return {d: round(float(v), 4) for d, v in s.items()}


def update_prices(u: dict) -> tuple[pd.DataFrame, dict]:
    syms = all_symbols(u)
    cur = read_prices()
    ohl = read_ohl()
    have = [s for s in syms if s in cur.columns and cur[s].notna().sum() > 200]
    # instruments whose open/high/low history is still missing get their whole history again (once)
    have_ohl = [s for s in have if s in ohl["high"].columns and ohl["high"][s].notna().sum() > 200]
    new = [s for s in syms if s not in have_ohl]
    report = {"incremental": len(have_ohl), "backfilled": [s for s in new if s not in have], "ohlBackfilled": len([s for s in new if s in have]), "missing": []}
    frames = []
    if have_ohl:
        last = cur[have_ohl].dropna(how="all").index.max()
        start = (dt.date.fromisoformat(last) - dt.timedelta(days=12)).isoformat()
        frames.append(yf_ohlc(have_ohl, start))
    for i in range(0, len(new), 60):   # backfills in chunks, so one bad symbol cannot sink the whole download
        frames.append(yf_ohlc(new[i:i + 60], BACKFILL_START))
    vol = read_volume()
    vnew = [s for s in syms if s not in vol.columns and s not in new]   # volume history, once per symbol
    vframes = [yf_ohlc(vnew[i:i + 60], BACKFILL_START) for i in range(0, len(vnew), 60)]
    report["volBackfilled"] = len(vnew)
    out = cur.copy()
    for f in frames:
        if not f or f.get("close") is None or f["close"].empty:
            continue
        out = _merge_frame(out, f["close"])
        for k in OHL_FIELDS:
            if k in f:
                ohl[k] = _merge_frame(ohl[k], f[k])
    # Yahoo quotes the 10-year yield in percent; guard against the old x10 convention.
    if "^TNX" in out.columns and out["^TNX"].dropna().median() > 20:
        out["^TNX"] = out["^TNX"] / 10
    for k in OHL_FIELDS:
        if "^TNX" in ohl[k].columns and ohl[k]["^TNX"].dropna().median() > 20:
            ohl[k]["^TNX"] = ohl[k]["^TNX"] / 10
    out = out[[c for c in syms if c in out.columns]]
    today = iso(today_utc())
    out = apply_cutoff(out)
    members = {m for g in u["groups"] for it in g["items"] for m in it.get("basket", [])}
    report["missingMembers"] = []
    for s in syms:
        key = "missingMembers" if s in members else "missing"
        if s not in out.columns or out[s].dropna().empty:
            report[key].append(s)
        else:
            last_s = out[s].dropna().index.max()
            if (dt.date.fromisoformat(today) - dt.date.fromisoformat(last_s)).days > 6:
                report[key].append(f"{s} (עד {last_s})")
    write_prices(out)
    try:
        cols = [c for c in syms if c in out.columns]
        write_ohl({k: apply_cutoff(v) if not v.empty else v for k, v in clean_ohl(ohl, out[cols]).items()}, cols)
    except Exception as e:   # the candles are a nice-to-have; the closes above are what the site runs on
        report["ohlError"] = f"{type(e).__name__}: {e}"[:200]
    try:
        for f in vframes + frames:      # the one-time histories first, this run's bars last (newest wins)
            if f and f.get("volume") is not None:
                vol = _merge_frame(vol, f["volume"])
        write_volume(apply_cutoff(vol) if not vol.empty else vol, [c for c in syms if c in out.columns])
    except Exception as e:
        report["volError"] = f"{type(e).__name__}: {e}"[:200]
    return with_baskets(out, u), report


def spx_long(cur: dict) -> dict:
    """S&P 500 closes back to 1990 for the forward-return studies."""
    start = "1990-01-01" if not cur or min(cur) > "1990-02-01" else (dt.date.fromisoformat(max(cur)) - dt.timedelta(days=12)).isoformat()
    f = yf_close(["^GSPC"], start)
    if f.empty:
        return {}
    s = f.iloc[:, 0].dropna()
    return {d: round(float(v), 2) for d, v in s.items()}


# --------------------------------------------------------------------------- analytics
def _rsi(s: pd.Series, n: int = 14) -> float:
    d = s.diff().dropna()
    if len(d) < n + 1:
        return float("nan")
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up.iloc[-1] / dn.iloc[-1] if dn.iloc[-1] > 0 else float("inf")
    return 100 - 100 / (1 + rs)


def _ret(s: pd.Series, n: int) -> float:
    return float(s.iloc[-1] / s.iloc[-1 - n] - 1) if len(s) > n else float("nan")


def _r(x, nd=4):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def trend_label(last, s50, s200, slope200) -> str:
    if any(v is None or not math.isfinite(v) for v in (last, s50, s200)):
        return "na"
    if last > s50 > s200 and slope200 >= 0:
        return "up"
    if last < s50 < s200 and slope200 <= 0:
        return "down"
    if s50 > s200 and last < s50:
        return "pullback"
    if s50 < s200 and last > s50:
        return "rebound"
    return "mixed"


def metrics(s: pd.Series) -> dict:
    s = s.dropna()
    if len(s) < 30:
        return {"n": len(s)}
    last = float(s.iloc[-1])
    sma50 = s.rolling(50).mean()
    sma200 = s.rolling(200).mean()
    s50 = float(sma50.iloc[-1]) if len(s) >= 50 else float("nan")
    s200 = float(sma200.iloc[-1]) if len(s) >= 200 else float("nan")
    slope200 = float(sma200.iloc[-1] / sma200.iloc[-21] - 1) if len(s) >= 221 else float("nan")
    w = s.iloc[-252:]
    hi, lo = float(w.max()), float(w.min())
    prev_year = s[s.index < f"{s.index[-1][:4]}-01-01"]
    lr = np.log(s).diff()
    dist200 = (s / sma200 - 1).dropna()
    d10 = dist200[dist200.index >= (dt.date.fromisoformat(s.index[-1]) - dt.timedelta(days=3653)).isoformat()]
    cur_d = float(dist200.iloc[-1]) if len(dist200) else float("nan")
    pct_d = float((d10 < cur_d).mean() * 100 + (d10 == cur_d).mean() * 50) if len(d10) > 250 else None
    return {
        "n": len(s), "last": _r(last, 6), "date": s.index[-1], "prev": _r(s.iloc[-2], 6),
        "d1": _r(last / float(s.iloc[-2]) - 1), "w1": _r(_ret(s, 5)), "m1": _r(_ret(s, 21)), "m3": _r(_ret(s, 63)),
        "m6": _r(_ret(s, 126)), "y1": _r(_ret(s, 252)),
        "mom121": _r(float(s.iloc[-22] / s.iloc[-253] - 1)) if len(s) > 253 else None,
        "ytd": _r(last / float(prev_year.iloc[-1]) - 1) if len(prev_year) else None,
        "ma50": _r(last / s50 - 1) if math.isfinite(s50) else None,
        "ma200": _r(last / s200 - 1) if math.isfinite(s200) else None,
        "slope200": _r(slope200),
        "rsi": _r(_rsi(s.iloc[-300:]), 1),
        "dd52": _r(last / hi - 1), "pos52": _r((last - lo) / (hi - lo) * 100 if hi > lo else None, 1),
        "hi52": _r(hi, 6), "lo52": _r(lo, 6),
        "vol20": _r(float(lr.iloc[-20:].std() * math.sqrt(252)), 4),
        "trend": trend_label(last, s50, s200, slope200 if math.isfinite(slope200) else 0),
        "pctD200": _r(pct_d, 1),
        "spark": [_r(v, 6) for v in s.iloc[-126:].tolist()],
    }


def relative(s: pd.Series, b: pd.Series) -> dict:
    """Performance of s against benchmark b, and rotation-chart coordinates."""
    j = pd.concat([s, b], axis=1, join="inner").dropna()
    if len(j) < 130:
        return {}
    a, bb = j.iloc[:, 0], j.iloc[:, 1]
    ex = {}
    for k, n in (("m1", 21), ("m3", 63), ("m6", 126), ("y1", 252)):
        if len(j) > n:
            ex[k] = _r((a.iloc[-1] / a.iloc[-1 - n]) / (bb.iloc[-1] / bb.iloc[-1 - n]) - 1)
    ratio = a / bb
    x = 100 * ratio / ratio.rolling(63).mean()
    y = 100 * x / x.shift(10)
    tail = []
    for k in range(25, -1, -5):  # weekly points over the last 5 weeks, oldest first
        i = len(x) - 1 - k
        if i >= 0 and math.isfinite(x.iloc[i]) and math.isfinite(y.iloc[i]):
            tail.append([_r(x.iloc[i], 2), _r(y.iloc[i], 2), x.index[i]])
    rs = ratio.iloc[-126:]
    vals = [v for v in (ex.get("m3"), ex.get("m6"), ex.get("y1")) if v is not None]
    rs_ma50 = ratio.rolling(50).mean()
    return {
        "ex": ex,
        "score": _r(sum(vals) / len(vals)) if vals else None,
        "rsUp": bool(ratio.iloc[-1] > rs_ma50.iloc[-1]) if math.isfinite(rs_ma50.iloc[-1]) else None,
        "rrg": tail,
        "rsSpark": [_r(v / rs.iloc[0] * 100, 3) for v in rs.tolist()],
    }


def corr_matrix(px: pd.DataFrame, syms: list[str], n: int = 63) -> dict:
    cols = [s for s in syms if s in px.columns]
    r = px[cols].dropna(how="all").pct_change(fill_method=None).iloc[-n:]
    r = r.dropna(axis=1, thresh=int(n * 0.8))
    c = r.corr(min_periods=int(n * 0.6))
    return {"syms": list(c.columns), "m": [[_r(v, 2) for v in row] for row in c.values.tolist()], "n": n,
            "from": r.index[0] if len(r) else None, "to": r.index[-1] if len(r) else None}


def avg_corr_series(px: pd.DataFrame, syms: list[str], n: int = 63, step: int = 5, years: int = 8) -> dict:
    cols = [s for s in syms if s in px.columns]
    r = px[cols].dropna(how="all").pct_change(fill_method=None)
    start = (today_utc() - dt.timedelta(days=365 * years)).isoformat()
    idx = [i for i in range(n, len(r)) if r.index[i] >= start]
    idx = idx[::-1][::step][::-1]
    d, v = [], []
    for i in idx:
        w = r.iloc[i - n + 1:i + 1].dropna(axis=1, thresh=int(n * 0.8))
        if w.shape[1] < 4:
            continue
        c = w.corr().values
        k = c.shape[0]
        avg = (c.sum() - k) / (k * k - k)
        if math.isfinite(avg):
            d.append(r.index[i]); v.append(_r(avg, 3))
    return {"d": d, "v": v}


def build_markets(px: pd.DataFrame, u: dict) -> dict:
    bench = px[u["benchmark"]].dropna() if u["benchmark"] in px.columns else None
    items, groups = {}, []
    for g in u["groups"]:
        groups.append({"id": g["id"], "name": g["name"], "kind": g["kind"], "items": [it["sym"] for it in g["items"]],
                       "core": [it["sym"] for it in g["items"] if it.get("core")]})
        for it in g["items"]:
            sym = it["sym"]
            if sym in items:
                items[sym]["groups"].append(g["id"])
                continue
            rec = {"sym": sym, "name": it["name"], "groups": [g["id"]],
                   **{k: it[k] for k in ("desc", "note", "ta", "unit", "yield") if k in it}}
            if sym in px.columns:
                rec.update(metrics(px[sym]))
                if it.get("yield") and rec.get("last") is not None:
                    ys = px[sym].dropna()
                    for k, n in (("d1", 1), ("w1", 5), ("m1", 21), ("m3", 63), ("m6", 126), ("y1", 252)):
                        rec[k] = _r(float(ys.iloc[-1] - ys.iloc[-1 - n]), 3) if len(ys) > n else None
                    prev_y = ys[ys.index < f"{ys.index[-1][:4]}-01-01"]
                    rec["ytd"] = _r(float(ys.iloc[-1] - prev_y.iloc[-1]), 3) if len(prev_y) else None
                    rec["chgMode"] = "pp"
                if g["kind"] == "factor" and bench is not None:
                    rec.update(relative(px[sym], bench))
            items[sym] = rec
    def core(gid):
        its = [it for g in u["groups"] if g["id"] == gid for it in g["items"]]
        c = [it["sym"] for it in its if it.get("core")]
        return c if c else [it["sym"] for it in its]
    sec_all = [it["sym"] for g in u["groups"] if g["id"] == "sectors" for it in g["items"]]
    spdr = [s for s in sec_all if s.startswith("XL")]
    lead = [s for g in u["groups"] if g["kind"] == "index" and g["id"] in ("us", "il", "eu", "asia", "am")
            for s in [it["sym"] for it in g["items"]] if s in items and items[s].get("ma200") is not None]
    above = [s for s in lead if items[s]["ma200"] > 0]
    return {
        "asof": max((it.get("date") or "") for it in items.values()),
        "groups": groups, "items": items,
        "corr": {"factors": corr_matrix(px, core("factors") + [u["benchmark"]]), "sectors": corr_matrix(px, core("sectors")),
                 "themes": corr_matrix(px, core("themes") + [u["benchmark"]]), "tech": corr_matrix(px, core("tech") + [u["benchmark"]])},
        "highs": highs_payload(px, u),
        "avgCorr": avg_corr_series(px, spdr),
        "breadth": {"n": len(lead), "above200": len(above), "up": sum(1 for s in lead if items[s].get("trend") == "up"),
                    "down": sum(1 for s in lead if items[s].get("trend") == "down")},
    }


def prices_payload(px: pd.DataFrame, years: int = 10, u: dict | None = None) -> dict:
    start = (today_utc() - dt.timedelta(days=int(365.25 * years))).isoformat()
    keep = None
    if u:   # the site's own symbols; basket members stay out of the file
        keep = {it["sym"] for g in u["groups"] for it in g["items"]} | {it["sym"] for it in u.get("hidden", [])} | set(u.get("highs", []))
    out = {}
    for c in px.columns:
        if keep is not None and c not in keep:
            continue
        s = px.loc[px.index >= start, c].dropna()
        if len(s) < 2:
            continue
        out[c] = {"t": [int((dt.date.fromisoformat(d) - dt.date(1970, 1, 1)).days) for d in s.index],
                  "v": [float(f"{v:.6g}") for v in s.values]}
    return out


def ohlc_file(sym: str) -> str:
    """File name (under data/ohlc/) of one instrument's candles; the site builds the same name."""
    import re
    return re.sub(r"[^A-Za-z0-9]", "_", sym) + ".json"


def ohlc_payloads(px: pd.DataFrame, years: int = 10, u: dict | None = None) -> dict[str, dict]:
    """Per instrument: open, high and low aligned to the closes in prices.json (same days), null where the
    day has no valid bar. Loaded by the site only when a chart opens."""
    ohl = read_ohl()
    if ohl["high"].empty:
        return {}
    vol = read_volume()
    start = (today_utc() - dt.timedelta(days=int(365.25 * years))).isoformat()
    keep = None
    if u:
        keep = {it["sym"] for g in u["groups"] for it in g["items"]} | {it["sym"] for it in u.get("hidden", [])} | set(u.get("highs", []))
    baskets = {it["sym"]: it["basket"] for g in u["groups"] for it in g["items"] if it.get("basket")} if u else {}
    out = {}
    for c in px.columns:
        bk = basket_ohl(px, ohl, c, baskets[c]) if c in baskets and (keep is None or c in keep) else None
        if (keep is not None and c not in keep) or (c not in ohl["high"].columns and not bk):
            continue
        s = px.loc[px.index >= start, c].dropna()
        if len(s) < 2:
            continue
        if bk:
            o, h, l = (bk[f].reindex(s.index) for f in OHL_FIELDS)
        else:
            o, h, l = (ohl[f][c].reindex(s.index) if c in ohl[f].columns else pd.Series(index=s.index, dtype=float) for f in OHL_FIELDS)
        n_ok = int((o.notna() & h.notna() & l.notna()).sum())
        if n_ok < 20:
            continue
        num = lambda x: None if x is None or not np.isfinite(x) else float(f"{x:.6g}")
        out[c] = {"sym": c, "t": [int((dt.date.fromisoformat(d) - dt.date(1970, 1, 1)).days) for d in s.index],
                  "o": [num(x) for x in o.values], "h": [num(x) for x in h.values], "l": [num(x) for x in l.values]}
        vv = vol[c].reindex(s.index) if c in vol.columns else None
        if vv is not None and vv.notna().sum() >= 20:
            out[c]["vol"] = [num(x) for x in vv.values]
    return out


def ratio_series(px: pd.DataFrame, a: str, b: str, nd: int = 5) -> dict:
    if a not in px.columns or b not in px.columns:
        return {}
    j = pd.concat([px[a], px[b]], axis=1, join="inner").dropna()
    return {d: round(float(x / y), nd) for d, x, y in zip(j.index, j.iloc[:, 0], j.iloc[:, 1]) if y > 0}


def column(px: pd.DataFrame, sym: str, nd: int = 4) -> dict:
    if sym not in px.columns:
        return {}
    s = px[sym].dropna()
    return {d: round(float(v), nd) for d, v in s.items()}


TICKER = ["^GSPC", "^NDX", "^DJI", "^RUT", "^VIX", "TA35.TA", "^TA125.TA", "^STOXX50E", "^GDAXI", "^FTSE", "^N225", "^HSI",
          "^TNX", "DX-Y.NYB", "ILS=X", "EURUSD=X", "GC=F", "CL=F", "HG=F", "BTC-USD"]
TICKER_NAMES = {"^VIX": "VIX", "^GSPC": "S&P 500", "^NDX": "Nasdaq 100", "^DJI": "Dow Jones", "^RUT": "Russell 2000",
                "^TNX": "אג\"ח 10 שנים", "ILS=X": "דולר/שקל", "BTC-USD": "ביטקוין"}


def ticker_payload(px: pd.DataFrame, u: dict) -> dict:
    """The scrolling quote strip under the header: last close and daily change."""
    names = {it["sym"]: it for g in u["groups"] for it in g["items"]}
    names.update({it["sym"]: it for it in u.get("hidden", []) if it["sym"] not in names})
    out = []
    for sym in TICKER:
        if sym not in px.columns:
            continue
        s = px[sym].dropna()
        if len(s) < 2:
            continue
        it = names.get(sym, {})
        is_y = bool(it.get("yield"))
        d1 = float(s.iloc[-1] - s.iloc[-2]) if is_y else float(s.iloc[-1] / s.iloc[-2] - 1)
        out.append({"sym": sym, "name": TICKER_NAMES.get(sym, it.get("name", sym)), "last": _r(s.iloc[-1], 6), "d1": _r(d1, 5),
                    "date": s.index[-1], "mode": "pp" if is_y else "pct", "unit": it.get("unit", ""),
                    "neutral": sym in ("ILS=X", "DX-Y.NYB", "EURUSD=X", "^VIX")})
    return {"items": out}
