"""Statistics tab ("סטטיסטיקה"): the annualized standard deviation of daily returns (volatility) of every stock in
Israel and in the US, over several look-back windows, with the index and the market-wide median for context.

    r_t      = ln(C_t / C_prev)            C_prev = the stock's previous close (a day without a close is skipped, so the
                                           next return spans it)
    σ_annual = stdev(r over the window) × √(returns in the window / years in the window)

The windows are calendar spans (30, 91, 182, 365 and 1,095 days), so the annualization factor is the number of returns
actually observed per year. For the US that is ≈ √252, the usual convention. It matters for Israel: Yahoo's TASE bars
have no Sunday sessions until the move to Monday-Friday trading in January 2026 (about 197 bars a year in 2014-2025),
so each Monday return spans two sessions; √252 would overstate the volatility of those years by about 13%, while
returns-per-year gets the annual variance right. A stock needs returns on at least 80% of the market's days in the
window, and the whole window must lie inside the stored history, or its value is empty.

Prices:
  Israel  data/prices/tase_close.csv: every share on the TASE from 2022 (pipeline/ilcharts.py, in the main run).
          A live bar of today is left out until the TASE close (17:45 Israel time, 14:30 on Friday).
  US      data/prices/us_close_<year>.csv: daily closes (split-adjusted, not dividend-adjusted) of every US common
          stock on NASDAQ's list (NYSE, NASDAQ, AMEX; ozkanpakdil/top-us-stock-tickers, the same list as the RS table)
          and every S&P 500 member, from Yahoo, from 2022. One file per year, so only the current year's file changes
          each day. update_us() runs in its own workflow (.github/workflows/stats.yml) once per US session: a new
          symbol gets its history once, the others the last RECENT_DAYS days. Yahoo back-adjusts the whole history
          for a split; when the stored closes before the downloaded days disagree with the new ones by a constant
          ratio, the stored history is rescaled by it (otherwise the split would look like a one-day crash).

Outputs:
  data/derived/stats_il.json, data/derived/stats_us.json   the site payload (the main run computes Israel after the
                                                            TASE bars are updated; the stats workflow computes the US)
  site: data/stats_<cty>.json, and data/stv/<cty>/<symbol>.json with each stock's closes for its rolling chart
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import shutil
import sys
import time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .common import ROOT, dump_json, today_utc

DERIVED = ROOT / "data" / "derived"
PRICES = ROOT / "data" / "prices"
OUT = {"il": DERIVED / "stats_il.json", "us": DERIVED / "stats_us.json"}
US_STATE = DERIVED / "stats_us_state.json"
CACHE = ROOT / ".cache"

# (key, calendar days, label)
WINDOWS = [("m1", 30, "חודש"), ("m3", 91, "3 חודשים"), ("m6", 182, "6 חודשים"), ("y1", 365, "שנה"), ("y3", 1095, "3 שנים")]
MIN_COVER = 0.5          # share of the market's days in the window on which the stock must have a return
FIRST_SLACK = 5          # days between a stock's first close and its first return that still count as a full window
JUMP_SHARE, JUMP_MOVE = 0.5, 0.25   # one day with >= 50% of the window's variance and a move of 25% or more is flagged
SELF_YEARS = 3           # a stock's current value against its own rolling values over this many years
SELF_MIN = 250           # ... when at least this many rolling values exist
SELF_KEYS = ("m1", "m3", "m6", "y1")
HIST_FROM = "2022-01-01"
RECENT_DAYS = 30
CHUNK = 100
RETRY_MISSING_DAYS = 7
PRUNE_DAYS = 60          # a symbol that left the list and has no close for this long is dropped from the panel

INDICES = {"us": [("^GSPC", "S&P 500"), ("^NDX", "נאסד\"ק 100"), ("^RUT", "ראסל 2000")],
           "il": [("^TA125.TA", "ת\"א 125"), ("TA35.TA", "ת\"א 35")]}
IL_TZ, NY_TZ = ZoneInfo("Asia/Jerusalem"), ZoneInfo("America/New_York")


# ---------------------------------------------------------------- the computation (the page has the same in JavaScript)

def log_returns(close: pd.DataFrame) -> pd.DataFrame:
    """ln(C_t / previous close), on the days the stock has a close; a missing day is spanned by the next return."""
    close = close.where(close > 0)
    prev = close.ffill().shift(1)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.log(close / prev)
    return r.where(close.notna())


def rolling_sigma(r: pd.DataFrame, days: int, min_cover: float = MIN_COVER) -> pd.DataFrame:
    """Annualized σ (%) over the trailing `days` calendar days at every date: returns dated in (t - days, t].
    Empty unless the stock's returns start by the window's start (FIRST_SLACK days of slack: the first return comes
    the session after the first close) and it has returns on at least min_cover of the market's days in the window."""
    idx = pd.DatetimeIndex(pd.to_datetime(r.index))
    rr = r.set_axis(idx)
    win = f"{days}D"
    sd = rr.rolling(win, min_periods=2).std()
    n = rr.rolling(win, min_periods=1).count()
    mkt = pd.Series(1.0, index=idx).rolling(win).count()
    years = days / 365.25
    with np.errstate(invalid="ignore"):
        sig = sd * np.sqrt(n / years) * 100
    ok = n.ge(mkt * min_cover - 1e-9, axis=0) & (n >= 2)
    first = rr.apply(lambda s: s.first_valid_index())
    first = pd.to_datetime(first.where(first.notna(), pd.Timestamp.max)).to_numpy(dtype="datetime64[ns]")
    start = (idx - pd.Timedelta(days=days - FIRST_SLACK)).to_numpy(dtype="datetime64[ns]")
    inside = np.greater_equal.outer(start, first) if len(idx) else np.zeros((0, r.shape[1]), dtype=bool)
    sig = sig.where(ok & inside)
    sig.index = r.index
    return sig


def one_day_moves(r: pd.DataFrame, asof: str, days: int, share: float = JUMP_SHARE, move: float = JUMP_MOVE) -> dict[str, list]:
    """Stocks whose σ over the window ending at asof is driven by one day: that day's squared deviation is at least
    `share` of the window's total and the move is at least `move` (often a corporate action the closes are not
    adjusted for, such as a reverse split or a rights issue, but it can be real). {symbol: [date, move %, share %]}"""
    start = (dt.date.fromisoformat(asof) - dt.timedelta(days=days)).isoformat()
    w = r[(r.index > start) & (r.index <= asof)]
    if w.empty:
        return {}
    dev2 = (w - w.mean()) ** 2
    tot = dev2.sum()
    big = dev2.max()
    sh = (big / tot).where(tot > 0)
    out = {}
    for s in sh.index[sh >= share]:
        d = dev2[s].idxmax()
        mv = math.expm1(float(w.at[d, s]))
        if abs(mv) >= move:
            out[s] = [d, round(mv * 100, 1), int(round(sh[s] * 100))]
    return out


def self_percentile(roll: pd.DataFrame, asof: str, years: int = SELF_YEARS, min_n: int = SELF_MIN) -> pd.Series:
    """Where each stock's last value stands among its own rolling values of the last `years` years (0-100)."""
    start = (dt.date.fromisoformat(asof) - dt.timedelta(days=int(365.25 * years))).isoformat()
    w = roll[roll.index > start]
    if w.empty:
        return pd.Series(dtype=float)
    last = w.iloc[-1]
    n = w.notna().sum()
    pct = w.le(last, axis=1).sum() / n * 100
    return pct.where((n >= min_n) & last.notna())


def self_ratio(roll: pd.DataFrame, asof: str, years: int = SELF_YEARS, min_n: int = SELF_MIN) -> pd.Series:
    """Each stock's last value divided by its own normal: the median of its rolling values over the last `years` years
    (1.6 = 60% more volatile than usual for it)."""
    start = (dt.date.fromisoformat(asof) - dt.timedelta(days=int(365.25 * years))).isoformat()
    w = roll[roll.index > start]
    if w.empty:
        return pd.Series(dtype=float)
    last, med, n = w.iloc[-1], w.median(), w.notna().sum()
    return (last / med).where((n >= min_n) & last.notna() & (med > 0))


def _r2(x) -> float | None:
    return None if x is None or not np.isfinite(x) else round(float(x), 2)


# ---------------------------------------------------------------- shared helpers

def file_name(sym: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", sym) + ".json"


def market_calendar(close: pd.DataFrame, share: float = 0.3) -> pd.DataFrame:
    """Drop odd rows (a holiday quote of a few symbols): keep the dates on which at least `share` of the usual
    number of stocks has a close."""
    cnt = close.notna().sum(axis=1)
    if cnt.empty:
        return close
    return close[cnt >= share * cnt.rolling(21, min_periods=1, center=True).median()]


def _r1(x) -> float | None:
    return None if x is None or not np.isfinite(x) else round(float(x), 1)


def il_session_cut(close: pd.DataFrame, now: dt.datetime | None = None) -> pd.DataFrame:
    """Leave out today's live TASE bar until the close has settled (17:45 Israel time, 14:30 on Friday)."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IL_TZ)
    today = now.date().isoformat()
    settle = dt.time(14, 30) if now.weekday() == 4 else dt.time(17, 45)
    if now.time() < settle:
        close = close[close.index < today]
    return close[close.index <= today]


def last_us_session(now: dt.datetime | None = None) -> str:
    """The last weekday whose 16:20 New York time has passed (holidays are not known here)."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(NY_TZ)
    d = now.date()
    if now.weekday() >= 5 or now.time() < dt.time(16, 20):
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def index_closes(syms: list[str], asof: str) -> dict[str, pd.Series]:
    p = PRICES / "close.csv"
    if not p.exists():
        return {}
    head = pd.read_csv(p, nrows=0).columns
    use = [s for s in syms if s in head]
    if not use:
        return {}
    df = pd.read_csv(p, index_col=0, usecols=["date", *use])
    df.index = df.index.astype(str)
    df = df[df.index <= asof]
    return {s: df[s].dropna() for s in use if df[s].notna().sum() > 30}


# ---------------------------------------------------------------- payload

def compute(close: pd.DataFrame, info: dict[str, dict], cty: str, big_key: str) -> dict:
    """The site payload for one country. close: date-string index × symbol; info: {symbol: row fields}."""
    close = market_calendar(close.sort_index())
    close = close.dropna(axis=1, how="all")
    asof = close.index[-1]
    r = log_returns(close)
    rolls = {k: rolling_sigma(r, d_) for k, d_, _ in WINDOWS}
    jumps = {k: one_day_moves(r, asof, d_) for k, d_, _ in WINDOWS}
    now = {k: rolls[k].iloc[-1] for k in rolls}
    pct = {k: self_percentile(rolls[k], asof) for k in SELF_KEYS}
    rat = {k: self_ratio(rolls[k], asof) for k in SELF_KEYS}
    last_date = close.apply(lambda s: s.last_valid_index())
    epoch = dt.date(1970, 1, 1)
    days = lambda ds: [(dt.date.fromisoformat(d) - epoch).days for d in ds]

    wkeys = [k for k, _, _ in WINDOWS]
    cols = ["s", *[c for c in ("n", "e", "sec", "g", "f", "sp", "cap", "to") if any(c in v for v in info.values())],
            "px", "d", *[f"v_{k}" for k in wkeys], *[f"p_{k}" for k in SELF_KEYS], *[f"x_{k}" for k in SELF_KEYS], "j", "file"]
    rows = []
    for sym in info:
        if sym not in close.columns:
            continue
        rec = info[sym]
        px = close[sym].dropna()
        vals = [_r1(now[k].get(sym)) for k in wkeys]
        if all(v is None for v in vals) and len(px) < 2:
            continue
        row = {"s": sym, **rec, "px": float(f"{px.iloc[-1]:.6g}"), "d": last_date[sym],
               **{f"v_{k}": v for k, v in zip(wkeys, vals)},
               **{f"p_{k}": (None if pct[k].get(sym) is None or not np.isfinite(pct[k].get(sym)) else int(round(pct[k][sym]))) for k in SELF_KEYS},
               **{f"x_{k}": _r2(rat[k].get(sym)) for k in SELF_KEYS},
               "j": {k: jumps[k][sym] for k in wkeys if sym in jumps[k] and now[k].get(sym) is not None and np.isfinite(now[k].get(sym))} or None,
               "file": file_name(sym)}
        rows.append([row.get(c) for c in cols])

    # market context: the index and the median stock, now and through time
    big = [s for s, v in info.items() if v.get(big_key) and s in close.columns]
    idx_close = index_closes([s for s, _ in INDICES[cty]], asof)
    idx_now, idx_hist = {}, {}
    if idx_close:
        ic = pd.DataFrame(idx_close)
        ic.index = ic.index.astype(str)
        ic = ic.sort_index()
        ir = log_returns(ic)
        for s, name in INDICES[cty]:
            if s not in ic.columns:
                continue
            vals, pcts, rats = {}, {}, {}
            for k, d_, _ in WINDOWS:
                rs_ = rolling_sigma(ir[[s]], d_)[s]
                vals[k] = _r1(rs_.iloc[-1])
                if k in SELF_KEYS:
                    p = self_percentile(rs_.to_frame(), asof)
                    pcts[k] = None if p.empty or not np.isfinite(p.iloc[0]) else int(round(p.iloc[0]))
                    x = self_ratio(rs_.to_frame(), asof)
                    rats[k] = None if x.empty else _r2(x.iloc[0])
                idx_hist.setdefault(s, {})[k] = rs_.reindex(close.index)
            idx_now[s] = {"name": name, "v": vals, "p": pcts, "x": rats, "d": ic[s].last_valid_index()}

    h_from = rolls["m1"].dropna(how="all").index
    h_from = h_from[0] if len(h_from) else asof
    hd = [d for d in close.index if d >= h_from]
    hist = {"t": days(hd), "med": {}, "big": {}, "idx": {s: {} for s in idx_hist}}
    for k in wkeys:
        rk = rolls[k].loc[hd]
        ok_n = rk.notna().sum(axis=1)
        hist["med"][k] = [_r1(x) for x in rk.median(axis=1).where(ok_n >= 20)]
        if big:
            rb = rk[[s for s in big if s in rk.columns]]
            hist["big"][k] = [_r1(x) for x in rb.median(axis=1).where(rb.notna().sum(axis=1) >= 10)]
        for s in idx_hist:
            hist["idx"][s][k] = [_r1(x) for x in idx_hist[s][k].loc[hd]]
    med_x: dict[str, dict] = {"med": {}, "big": {}}
    for k in SELF_KEYS:            # the median stock's σ now against its own median over the last SELF_YEARS years
        for nm in ("med", "big"):
            ser = hist[nm].get(k) or []
            x = self_ratio(pd.Series([np.nan if v is None else v for v in ser], index=hd[:len(ser)], dtype=float).to_frame(), asof)
            med_x[nm][k] = _r2(x.iloc[0]) if len(x) else None
    mkt_n = {k: int(pd.Series(1, index=pd.to_datetime(close.index)).rolling(f"{d_}D").count().iloc[-1]) for k, d_, _ in WINDOWS}
    start = {k: (dt.date.fromisoformat(asof) - dt.timedelta(days=d_ - 1)).isoformat() for k, d_, _ in WINDOWS}
    return {"cty": cty, "asof": asof, "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
            "windows": [{"k": k, "days": d_, "l": l, "n": mkt_n[k], "from": start[k]} for k, d_, l in WINDOWS],
            "minCover": MIN_COVER, "slack": FIRST_SLACK, "selfYears": SELF_YEARS, "histFrom": close.index[0], "jump": [JUMP_SHARE, JUMP_MOVE],
            "obsPerYear": round(mkt_n["y1"] / (365 / 365.25), 1),
            "index": idx_now, "medX": med_x, "bigKey": big_key, "cols": cols, "rows": rows, "hist": hist, "cal": days(list(close.index))}


# ---------------------------------------------------------------- Israel

def il_info() -> dict[str, dict]:
    cfg = json.loads((ROOT / "config" / "tase_all.json").read_text(encoding="utf-8"))
    secs = cfg.get("sectors", {})
    out = {}
    for s in cfg["stocks"]:
        out[s["sym"]] = {"n": s["name"], "e": s.get("en", ""), "sec": s.get("sec", ""), "g": (secs.get(s.get("sec", "")) or {}).get("g", ""),
                         "f": s.get("f", "")}
    return out


def il_closes() -> tuple[pd.DataFrame, pd.DataFrame]:
    """TASE closes for the statistics: final sessions only, and a day without trades (no volume and the same close
    as before: Yahoo repeats the last price) left empty, so the next trade's return spans it instead of a zero
    return pulling the volatility down. Returns (closes, volume)."""
    close = pd.read_csv(PRICES / "tase_close.csv", index_col=0)
    close.index = close.index.astype(str)
    close = il_session_cut(close.sort_index())
    vol = pd.read_csv(PRICES / "tase_volume.csv", index_col=0)
    vol.index = vol.index.astype(str)
    vol = vol.reindex(index=close.index, columns=close.columns)
    return drop_no_trade(close, vol), vol


def drop_no_trade(close: pd.DataFrame, vol: pd.DataFrame) -> pd.DataFrame:
    """Blank the closes of days without trades: the same close as the previous one and no volume (the stored
    volume of such a day is empty; 0 on Yahoo)."""
    vol = vol.reindex(index=close.index, columns=close.columns)
    same = close.eq(close.ffill().shift(1))
    return close.mask(same & (vol.isna() | vol.eq(0)))


def run_il() -> tuple[dict, str]:
    close, vol = il_closes()
    info = il_info()
    to = (vol.fillna(0) * close.ffill() / 100).iloc[-20:].mean()   # agorot -> shekels, 20 sessions (a day without trades counts as 0)
    for s in info:
        info[s]["to"] = None if s not in to.index or not np.isfinite(to[s]) else round(float(to[s]) / 1e6, 3)
        info[s]["i"] = "i" in info[s]["f"]
    out = compute(close[[s for s in info if s in close.columns]], info, "il", "i")
    dump_json(OUT["il"], out)
    n = sum(1 for r in out["rows"] if r[out["cols"].index("v_y1")] is not None)
    return out, f"{len(out['rows'])} מניות עד {out['asof']} · σ שנתי ל-{n}"


# ---------------------------------------------------------------- US prices

def us_files() -> list:
    return sorted(PRICES.glob("us_close_*.csv"))


def read_us() -> pd.DataFrame:
    parts = []
    for p in us_files():
        df = pd.read_csv(p, index_col=0)
        df.index = df.index.astype(str)
        parts.append(df)
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, axis=0, sort=False)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


def write_us(close: pd.DataFrame) -> list[str]:
    """One file per year (only the years whose content changed are written). Returns the years written."""
    PRICES.mkdir(parents=True, exist_ok=True)
    years = sorted(set(close.index.str[:4]))
    wrote = []
    for y in years:
        part = close[close.index.str[:4] == y].dropna(axis=1, how="all")
        part = part.reindex(columns=sorted(part.columns))
        part.index.name = "date"
        txt = part.to_csv(float_format="%.6g", lineterminator="\n")
        p = PRICES / f"us_close_{y}.csv"
        if not p.exists() or p.read_text() != txt:
            p.write_text(txt)
            wrote.append(y)
    for p in us_files():
        if p.stem.split("_")[-1] not in years:
            p.unlink()
    return wrote


def norm_sym(s: str) -> str:
    return str(s).strip().upper().replace("/", "-").replace(".", "-")


def us_universe() -> tuple[dict[str, dict], str]:
    """{Yahoo symbol: {n, sec, g, sp, cap}}: every common stock on NASDAQ's list and every S&P 500 member."""
    from .rs import _git, clean_name, security_kind, GICS_TO_NAS
    d = CACHE / "tickers_now"
    shutil.rmtree(d, ignore_errors=True)
    d.parent.mkdir(parents=True, exist_ok=True)
    _git(["clone", "-q", "--depth", "1", "--single-branch", "--branch", "main", "https://github.com/ozkanpakdil/top-us-stock-tickers.git", str(d)])
    df = pd.read_csv(d / "tickers" / "all.csv", dtype={"symbol": str})
    df = df[df["symbol"].notna() & ~df["symbol"].str.contains(r"\^", regex=True)]
    df = df[df["name"].fillna("").map(security_kind) == "stock"].drop_duplicates("symbol")
    out: dict[str, dict] = {}
    for _, r in df.iterrows():
        cap = r.get("marketCap")
        out[norm_sym(r["symbol"])] = {"n": clean_name(r["name"]), "sec": str(r.get("industry") or "Uncategorized"), "g": "", "sp": 0,
                                       "cap": round(float(cap) / 1e6, 1) if pd.notna(cap) and cap > 0 else None}
    src = f"NASDAQ ({len(out)})"
    try:
        from .breadth import members
        _, msrc, mem = members()
        for ysym, (nm, sec) in mem.items():
            k = norm_sym(ysym)
            if k not in out:
                out[k] = {"n": nm, "sec": GICS_TO_NAS.get(sec, "Uncategorized"), "g": sec, "sp": 1, "cap": None}
            else:
                out[k]["g"], out[k]["sp"] = sec, 1
        src += f" + S&P 500 ({msrc})"
    except Exception as e:
        src += f" · רשימת S&P 500 לא נטענה: {type(e).__name__}"
    return out, src


def _download(syms: list[str], start: str, deadline: float, log: list) -> tuple[pd.DataFrame, list[str]]:
    """Closes for the symbols (chunks of CHUNK), until the deadline. Returns (closes, symbols not tried)."""
    from .markets import yf_ohlc
    got = pd.DataFrame()
    for j in range(0, len(syms), CHUNK):
        if time.time() > deadline:
            return got, syms[j:]
        part = syms[j:j + CHUNK]
        t0 = time.time()
        bars = None
        for attempt in range(2):
            try:
                bars = yf_ohlc(part, start)
                break
            except Exception as e:
                log.append(f"chunk {j}: {type(e).__name__}: {str(e)[:120]}")
                time.sleep(20)
        n = 0
        if bars and not bars["close"].empty:
            c = bars["close"]
            c = c[[s for s in part if s in c.columns and c[s].notna().any()]]
            n = c.shape[1]
            got = c if got.empty else pd.concat([got, c], axis=1)
        log.append(f"chunk {j}+{len(part)} from {start}: {n} with data, {time.time() - t0:.1f}s")
    return got, []


def rescale_for_splits(cur: pd.DataFrame, new: pd.DataFrame, tol: float = 0.01) -> dict[str, float]:
    """Yahoo back-adjusts a stock's whole history after a split. Where the stored closes on the first downloaded
    days differ from the new ones by a ratio (old / new), rescale the stored history before those days by it, in
    place. Returns {symbol: ratio}."""
    out = {}
    for s in new.columns:
        if s not in cur.columns:
            continue
        nw = new[s].dropna()
        if nw.empty:
            continue
        ov = cur[s].reindex(nw.index).dropna()
        if len(ov) < 2:
            continue
        ratio = (ov / nw.reindex(ov.index)).iloc[:3]
        r0, r = float(ratio.iloc[0]), float(ratio.median())
        if not (np.isfinite(r0) and np.isfinite(r)) or r0 <= 0 or abs(r0 - 1) <= tol:
            continue
        if (ratio / r - 1).abs().max() > tol:      # the split falls inside the first days: the earliest day decides
            if abs(r0 - 1) < 0.2:
                continue
            r = r0
        before = cur.index < nw.index[0]
        cur.loc[before, s] = cur.loc[before, s] / r
        out[s] = round(r, 4)
    return out


def update_us(budget_s: float = 1500) -> tuple[dict, str]:
    t_start = time.time()
    deadline = t_start + budget_s
    log: list[str] = []
    uni, src = us_universe()
    cur = read_us()
    prev = json.loads(US_STATE.read_text(encoding="utf-8")) if US_STATE.exists() else {}
    missing_prev: dict = prev.get("missing", {})
    today = today_utc()
    retry_after = (today - dt.timedelta(days=RETRY_MISSING_DAYS)).isoformat()
    have = set(cur.columns[cur.notna().any()]) if not cur.empty else set()
    old = sorted(s for s in uni if s in have)
    new = sorted(s for s in uni if s not in have and missing_prev.get(s, "") < retry_after)
    rec, left_old = _download(old, (today - dt.timedelta(days=RECENT_DAYS)).isoformat(), deadline, log)
    full, left_new = _download(new, HIST_FROM, deadline, log)
    again = [s for s in new if s not in left_new and (full.empty or s not in full.columns)]
    if again and len(again) <= 300 and time.time() < deadline:     # one more try (yfinance's cache sometimes fails a symbol)
        time.sleep(5)
        more, _ = _download(again, HIST_FROM, deadline, log)
        if not more.empty:
            full = more if full.empty else pd.concat([full, more], axis=1)
    last = last_us_session()
    split = {}
    if not rec.empty:
        rec = rec[rec.index <= last]
        split = rescale_for_splits(cur, rec)
    merged = cur.copy()
    for fr in (rec, full):
        if fr is None or fr.empty:
            continue
        fr = fr[fr.index <= last]
        merged = merged.reindex(index=merged.index.union(fr.index), columns=merged.columns.union(fr.columns))
        merged.update(fr)          # the newest download wins where it has a close
    if merged.empty:
        raise ValueError("no US closes")
    merged = merged[merged.index >= HIST_FROM].sort_index()
    merged = market_calendar(merged)
    asof = merged.index[-1]
    lastv = merged.apply(lambda s: s.last_valid_index())
    stale_cut = (dt.date.fromisoformat(asof) - dt.timedelta(days=PRUNE_DAYS)).isoformat()
    drop = [s for s in merged.columns if s not in uni and (not isinstance(lastv[s], str) or lastv[s] < stale_cut)]
    merged = merged.drop(columns=drop)
    wrote = write_us(merged)
    got = set(merged.columns[merged.notna().any()])
    tried_new = set(new) - set(left_new)
    missing = {s: (today.isoformat() if s in tried_new else missing_prev.get(s, today.isoformat())) for s in uni if s not in got and s not in left_new}
    state = {"asof": asof, "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "universe": len(uni), "src": src,
             "n": len(got & set(uni)), "missing": missing, "pending": sorted(left_old + left_new), "splits": split,
             "dropped": drop, "wrote": wrote, "seconds": round(time.time() - t_start), "log": log[-60:],
             "info": uni}
    dump_json(US_STATE, state)
    msg = (f"{state['n']} מתוך {len(uni)} מניות עד {asof}" + (f", היסטוריה ל-{len(tried_new & got)} חדשות" if new else "")
           + (f", {len(missing)} בלי נתונים ב-Yahoo" if missing else "") + (f", {len(state['pending'])} ממתינות לריצה הבאה" if state["pending"] else "")
           + (f", התאמת פיצול ל-{len(split)}" if split else "") + f" · {state['seconds']} שניות")
    return state, msg


def us_status() -> tuple[bool, str | None, str]:
    """For the main run's status list: (ok, as-of, message) of the last US update (the stats workflow)."""
    if not US_STATE.exists():
        return False, None, "עדיין לא רצה"
    s = json.loads(US_STATE.read_text(encoding="utf-8"))
    exp = last_us_session()
    late = (dt.date.fromisoformat(exp) - dt.date.fromisoformat(s["asof"])).days
    msg = f"{s.get('n')} מתוך {s.get('universe')} מניות עד {s['asof']} · עודכן {s.get('built', '')}"
    if s.get("pending"):
        msg += f" · {len(s['pending'])} ממתינות"
    return late <= 4, s["asof"], msg


def run_us() -> tuple[dict, str]:
    if not US_STATE.exists():
        raise ValueError("no US prices yet (the stats workflow has not run)")
    state = json.loads(US_STATE.read_text(encoding="utf-8"))
    info = state.get("info") or {}
    close = read_us()
    close = close[close.index <= last_us_session()]
    out = compute(close[[s for s in info if s in close.columns]], info, "us", "sp")
    dump_json(OUT["us"], out)
    n = sum(1 for r in out["rows"] if r[out["cols"].index("v_y1")] is not None)
    return out, f"{len(out['rows'])} מניות עד {out['asof']} · σ שנתי ל-{n}"


# ---------------------------------------------------------------- site

def site_files() -> dict[str, object]:
    """{relative path under site/data: object}: the two payloads and each stock's closes (from the first date of the
    payload's calendar), for the rolling chart the page draws."""
    files: dict[str, object] = {}
    epoch = dt.date(1970, 1, 1)
    for cty in ("il", "us"):
        if not OUT[cty].exists():
            continue
        pay = json.loads(OUT[cty].read_text(encoding="utf-8"))
        try:     # the payload's own calendar, so the page computes on the same days as the table
            close = read_us() if cty == "us" else il_closes()[0]
            close.index = close.index.astype(str)
            close = close.reindex([(epoch + dt.timedelta(days=t)).isoformat() for t in pay["cal"]])
        except Exception:
            close = pd.DataFrame()
        if not close.empty:
            ci = pay["cols"].index("s")
            for r in pay["rows"]:
                s = r[ci]
                if s not in close.columns:
                    continue
                c = close[s].to_numpy(dtype=float)
                ok = np.flatnonzero(np.isfinite(c))
                if len(ok) < 2:
                    continue
                c = c[ok[0]:]
                files[f"stv/{cty}/{file_name(s)}"] = {"s": s, "i0": int(ok[0]), "c": [None if not np.isfinite(x) else float(f"{x:.6g}") for x in c]}
        files[f"stats_{cty}.json"] = pay
    return files


if __name__ == "__main__":
    if "--us" in sys.argv:
        st, msg = update_us(float(next((a.split("=")[1] for a in sys.argv if a.startswith("--budget=")), 1500)))
        print(msg)
        print("\n".join(st["log"][-12:]))
        out, msg = run_us()
        print(msg)
    if "--il" in sys.argv:
        print(run_il()[1])
