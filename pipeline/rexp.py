"""Rate expectations: the policy-rate path the market prices, for the Fed and for the Bank of Israel. Macro tab, in the
US view (section "rexp") and the Israeli view ("il-rexp").

US: 30-day fed funds futures (CBOT ZQ) from Yahoo, one contract per month (ZQZ26.CBT ...). A contract settles at 100
    minus the month's average effective fed funds rate (EFFR), so 100 - price is the average rate the market expects for
    that month. The rate after each FOMC meeting follows the CME FedWatch method: with the rate before the meeting
    (r0), the month's average (avg), its length (N) and the decision day (D; the new rate applies from day D + 1),
    r1 = (N * avg - D * r0) / (N - D); when the next month has no meeting, its whole average is the post-meeting rate
    (steadier for a meeting late in the month). The first r0 is the latest EFFR (FRED DFF). Yahoo keeps no expired
    contracts, so every contract's closes are stored in data/prices/zq.csv as they come; the 12-month series starts
    where the contract a year ahead of a day is still listed (late 2025) and grows from there.
Israel: no rate futures; the makam (Treasury bill) yields for 1-12 months, daily from the Bank of Israel (SECDWH
    DWH_SRC_0340-0351), in data/prices/makam.csv. Each day a quadratic curve y(t) is fitted to the continuously compounded
    yields of 2-12 months over the last 5 trading days (pooled, which cuts the day-to-day noise of single bills); its
    forward curve f(t) = d(t*y)/dt gives the path, and the expected Bank of Israel rate at t is today's rate plus
    f(t) - f(0). Using the change and not the level leaves out the makam's spread below the policy rate (liquidity,
    tax), assumed the same along the year. The 1-month bill is left out: its yield jumps near maturities.
Both: the probabilities split the expected cumulative change between the two nearest 25 bp steps (as FedWatch's
    two-outcome case); a market that prices more than one path is shown only by its average.
Output: series us_effr, us_rexp_1y, us_rexp_chg, il_rexp_1y, il_rexp_chg (data/series), and data/derived/rexp.json with
the path by meeting today and a week, a month and three months ago."""
from __future__ import annotations

import calendar
import csv
import datetime as dt
import io
import json
import math

import numpy as np
import pandas as pd

from .common import ROOT, dump_json, get, merge_series, read_series, save_probe, today_utc

CFG = ROOT / "config" / "rexp.json"
OUT = ROOT / "data" / "derived" / "rexp.json"
ZQ_CSV = ROOT / "data" / "prices" / "zq.csv"
MAKAM_CSV = ROOT / "data" / "prices" / "makam.csv"
BOI = "https://edge.boi.gov.il/FusionEdgeServer/sdmx/v2/data/dataflow/BOI.STATISTICS"
MAKAM_KEYS = {m: f"DWH_SRC_0{339 + m}" for m in range(1, 13)}     # months to maturity -> BoI series
MON = "FGHJKMNQUVXZ"
SNAPS = (("now", 0), ("w1", 7), ("m1", 30), ("m3", 91))


def load() -> dict:
    return json.loads(CFG.read_text(encoding="utf-8"))


def _r(x, nd=4):
    return None if x is None or not isinstance(x, (int, float, np.floating)) or not math.isfinite(float(x)) else round(float(x), nd)


def _read_wide(p) -> pd.DataFrame:
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_csv(p, index_col=0, dtype={0: str})
    df.index = df.index.astype(str)
    return df.sort_index()


def _write_wide(p, df: pd.DataFrame) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    df = df.sort_index()
    df.index.name = "date"
    df.to_csv(p, float_format="%.6g")


def _merge(cur: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    if new is None or new.empty:
        return cur
    out = cur.reindex(index=cur.index.union(new.index)) if not cur.empty else pd.DataFrame(index=new.index)
    for c in new.columns:
        v = new[c].dropna()
        if c not in out.columns:
            out[c] = np.nan
        out.loc[v.index, c] = v.values
    return out.sort_index()


def two_point(cum_bp: float) -> list[dict]:
    """The expected cumulative change split between the two nearest 25 bp steps: [{bp, p}], most likely first."""
    k = math.floor(cum_bp / 25 + 1e-9)
    f = cum_bp / 25 - k
    out = [{"bp": 25 * k, "p": _r(1 - f, 3)}, {"bp": 25 * (k + 1), "p": _r(f, 3)}]
    return sorted([o for o in out if o["p"] and o["p"] >= 0.005], key=lambda o: -o["p"])


# ------------------------------------------------------------------ US: fed funds futures
def _month_key(y: int, m: int) -> str:
    return f"{y:04d}-{m:02d}"


def _add_months(y: int, m: int, k: int) -> tuple[int, int]:
    i = y * 12 + (m - 1) + k
    return i // 12, i % 12 + 1


def zq_symbol(key: str) -> str:
    y, m = int(key[:4]), int(key[5:])
    return f"ZQ{MON[m - 1]}{y % 100:02d}.CBT"


def update_zq(cfg: dict) -> tuple[pd.DataFrame, list[str]]:
    """Closes of the listed monthly contracts, merged into data/prices/zq.csv (columns: contract month YYYY-MM)."""
    from .markets import yf_close
    cur = _read_wide(ZQ_CSV)
    t = today_utc()
    keys = [_month_key(*_add_months(t.year, t.month, k)) for k in range(int(cfg.get("months_ahead", 18)))]
    new = [k for k in keys if k not in cur.columns or cur[k].notna().sum() < 20]
    old = [k for k in keys if k not in new]
    frames = []
    if new:
        frames.append(yf_close([zq_symbol(k) for k in new], cfg.get("zq_from", "2023-01-01")))
    if old:
        frames.append(yf_close([zq_symbol(k) for k in old], (t - dt.timedelta(days=20)).isoformat()))
    back = {zq_symbol(k): k for k in keys}
    got = []
    for f in frames:
        if f is None or f.empty:
            continue
        f = f.rename(columns=back)
        f = f[[c for c in f.columns if c in keys]]
        f = f.where((f > 80) & (f < 101))          # 100 minus a rate of -1% to 20%: anything else is a bad tick
        got += [c for c in f.columns if f[c].notna().any()]
        cur = _merge(cur, f)
    if not cur.empty:
        _write_wide(ZQ_CSV, cur[sorted(cur.columns)])
    return cur, sorted(set(got))


def us_paths(zq: pd.DataFrame, effr: pd.Series, lower: pd.Series, meetings: list[str], on: str) -> dict | None:
    """The implied rate after each meeting after day `on`, from that day's contract closes."""
    if on not in zq.index:
        return None
    px = zq.loc[on]
    e = effr[effr.index <= on]
    if e.empty:
        return None
    r0, d0 = float(e.iloc[-1]), dt.date.fromisoformat(on)
    lo = lower[lower.index <= on]
    spread = r0 - float(lo.iloc[-1]) if len(lo) else None
    avg = {k: 100 - float(v) for k, v in px.items() if pd.notna(v)}
    mtg = [dt.date.fromisoformat(m) for m in meetings if m > on]
    mtg_months = {_month_key(m.year, m.month) for m in mtg}
    out, r_pre = [], r0
    for m in mtg:
        key = _month_key(m.year, m.month)
        nxt = _month_key(*_add_months(m.year, m.month, 1))
        if nxt not in mtg_months and nxt in avg:
            r_post = avg[nxt]
        elif key in avg:
            n = calendar.monthrange(m.year, m.month)[1]
            # the days of the month before the meeting: from `on` the expected r_pre, before `on` the rate that was
            r_post = (n * avg[key] - m.day * r_pre) / (n - m.day)
        else:
            break
        out.append({"date": m.isoformat(), "rate": _r(r_post), "move": _r((r_post - r_pre) * 100, 1), "cum": _r((r_post - r0) * 100, 1)})
        r_pre = r_post
    return {"on": on, "effr": _r(r0), "spread": _r(spread), "path": out}


def us_run(cfg: dict) -> tuple[dict, dict, str]:
    from .sources import _fred_csv
    zq, got = update_zq(cfg)
    if zq.empty:
        raise ValueError("no fed funds futures")
    series = {}
    for code, sid in (("DFF", "us_effr"), ("DFEDTARL", "_lower")):
        r = _fred_csv(code)
        pts = {}
        for row in csv.DictReader(io.StringIO(r.text)):
            d = row.get("observation_date") or row.get("DATE") or row.get("date")
            v = row.get(code)
            try:
                pts[str(d)[:10]] = float(v)
            except (TypeError, ValueError):
                continue
        if len(pts) < 100:
            save_probe(f"fred_{code}", r.text[:2000])
            raise ValueError(f"FRED {code}: {len(pts)} rows")
        series[sid] = pts
    effr = pd.Series(series["us_effr"]).sort_index()
    lower = pd.Series(series["_lower"]).sort_index()
    since = (today_utc() - dt.timedelta(days=4 * 365)).isoformat()
    out_series = {"us_effr": {d: v for d, v in series["us_effr"].items() if d >= "2000-01-01"}}
    # the expected rate a year ahead: the contract of the month a year after each day, while it is listed
    y1, chg = {}, {}
    for d in zq.index:
        if d < since:
            continue
        x = dt.date.fromisoformat(d) + dt.timedelta(days=365)
        k = _month_key(x.year, x.month)
        v = zq.at[d, k] if k in zq.columns else np.nan
        e = effr[effr.index <= d]
        if pd.notna(v) and len(e):
            y1[d] = round(100 - float(v), 4)
            chg[d] = round((100 - float(v) - float(e.iloc[-1])) * 100, 2)
    out_series["us_rexp_1y"], out_series["us_rexp_chg"] = y1, chg
    days = [d for d in zq.index if zq.loc[d].notna().sum() >= 6]
    if not days:
        raise ValueError("fed funds futures: no day with enough contracts")
    last = days[-1]
    snaps = {}
    for name, back in SNAPS:
        ref = (dt.date.fromisoformat(last) - dt.timedelta(days=back)).isoformat()
        on = [d for d in days if d <= ref]
        if on:
            p = us_paths(zq, effr, lower, cfg["meetings"], on[-1])
            if p:
                snaps[name] = p
    now = snaps.get("now")
    if not now or not now["path"]:
        raise ValueError("fed funds futures: no path")
    for m in now["path"]:
        m["odds"] = two_point(m["cum"])
        if now.get("spread") is not None:
            m["lower"] = _r(m["rate"] - now["spread"])     # the target range's lower bound the rate implies
    lo_now = float(lower.iloc[-1]) if len(lower) else None
    res = {"asof": last, "effr": now["effr"], "effrDate": effr.index[-1], "target": [_r(lo_now), _r(lo_now + 0.25)] if lo_now is not None else None,
           "path": now["path"], "snaps": {k: {"on": v["on"], "effr": v["effr"], "rates": {m["date"]: m["rate"] for m in v["path"]}} for k, v in snaps.items()},
           "contracts": {k: _r(100 - float(zq.at[last, k])) for k in zq.columns if pd.notna(zq.at[last, k])},
           "src": "CBOT 30-Day Fed Funds futures (Yahoo Finance) · EFFR: FRED DFF"}
    nxt = now["path"][0]
    msg = f"פד: {len(got)} חוזים עד {last} · EFFR {now['effr']:.2f}% · הישיבה הבאה ({nxt['date']}) {nxt['move']:+.0f} נ\"ב"
    return out_series, res, msg


# ------------------------------------------------------------------ Israel: makam curve
def update_makam() -> pd.DataFrame:
    cur = _read_wide(MAKAM_CSV)
    start = "2000-01-01" if cur.empty or cur.shape[1] < 12 else (dt.date.fromisoformat(cur.index[-1]) - dt.timedelta(days=30)).isoformat()
    new = {}
    for m, key in MAKAM_KEYS.items():
        r = get(f"{BOI}/SECDWH/1.0/{key}", params={"startperiod": start, "format": "csv"}, timeout=90, tries=2)
        pts = {}
        for row in csv.DictReader(io.StringIO(r.text)):
            try:
                pts[str(row["TIME_PERIOD"])[:10]] = float(row["OBS_VALUE"])
            except (KeyError, TypeError, ValueError):
                continue
        new[str(m)] = pd.Series(pts, dtype=float)
    df = pd.DataFrame(new)
    df = df.where((df > -2) & (df < 25))
    if df.dropna(how="all").empty:
        raise ValueError("BoI makam: no rows")
    cur = _merge(cur, df)
    _write_wide(MAKAM_CSV, cur[[c for c in map(str, range(1, 13)) if c in cur.columns]])
    return cur


def _fit(block: np.ndarray, t: np.ndarray, min_months: int) -> np.ndarray | None:
    """Least-squares quadratic y(t) = b0 + b1 t + b2 t^2 over every yield in the block (rows = days)."""
    tt = np.tile(t, (block.shape[0], 1))
    ok = np.isfinite(block) & (tt >= min_months / 12 - 1e-9)
    if ok.sum() < 8 or len(np.unique(tt[ok])) < 4:
        return None
    x = tt[ok]
    b, *_ = np.linalg.lstsq(np.vstack([np.ones_like(x), x, x * x]).T, block[ok], rcond=None)
    return b


def _fwd(b: np.ndarray, t: float) -> float:
    return float(b[0] + 2 * b[1] * t + 3 * b[2] * t * t)


def il_curves(mk: pd.DataFrame, pool: int, min_months: int, since: str | None = None) -> dict[str, np.ndarray]:
    cols = [c for c in map(str, range(1, 13)) if c in mk.columns]
    t = np.array([int(c) / 12 for c in cols])
    y = np.log1p(mk[cols].to_numpy(dtype=float) / 100) * 100      # continuously compounded, %
    out = {}
    for i, d in enumerate(mk.index):
        if since and d < since:
            continue
        b = _fit(y[max(0, i - pool + 1):i + 1], t, min_months)
        if b is not None:
            out[d] = b
    return out


def il_path(b: np.ndarray, rate: float, on: str, meetings: list[list[str]]) -> list[dict]:
    d0 = dt.date.fromisoformat(on)
    out = []
    for ann, eff in meetings:
        if ann <= on:
            continue
        t = (dt.date.fromisoformat(eff) - d0).days / 365.25
        if t > 1.0 + 1e-9:          # the curve ends at 12 months
            break
        v = rate + (_fwd(b, t) - _fwd(b, 0)) / 100 * 100
        out.append({"date": ann, "eff": eff, "rate": _r(v), "cum": _r((v - rate) * 100, 1)})
    prev = rate
    for m in out:
        m["move"] = _r((m["rate"] - prev) * 100, 1)
        prev = m["rate"]
    return out


def il_run(cfg: dict) -> tuple[dict, dict, str]:
    mk = update_makam()
    boi = pd.Series(read_series("boi_rate")).sort_index()
    if boi.empty:
        raise ValueError("no Bank of Israel rate stored")
    days = pd.Index(sorted(set(mk.index) | set(boi.index)))
    rate = boi.reindex(days).ffill()
    full = len(read_series("il_rexp_chg")) < 500
    curves = il_curves(mk, int(cfg.get("pool_days", 5)), int(cfg.get("min_months", 2)), None if full else (today_utc() - dt.timedelta(days=60)).isoformat())
    y1, chg = {}, {}
    for d, b in curves.items():
        r = rate.get(d)
        if r is None or not math.isfinite(r):
            continue
        c = _fwd(b, 1.0) - _fwd(b, 0.0)
        y1[d], chg[d] = round(float(r) + c, 4), round(c * 100, 2)
    if not curves:
        raise ValueError("makam: no curve")
    last = max(curves)
    snaps, path = {}, []
    for name, back in SNAPS:
        ref = (dt.date.fromisoformat(last) - dt.timedelta(days=back)).isoformat()
        on = [d for d in curves if d <= ref]
        if not on and name != "now":
            # the older snapshots of a short incremental run: fit again from the stored yields
            more = il_curves(mk, int(cfg.get("pool_days", 5)), int(cfg.get("min_months", 2)), (dt.date.fromisoformat(ref) - dt.timedelta(days=15)).isoformat())
            on = [d for d in more if d <= ref]
            curves.update({d: more[d] for d in on[-1:]})
        if not on:
            continue
        d = max(on)
        p = il_path(curves[d], float(rate.get(d)), d, cfg["meetings"])
        snaps[name] = {"on": d, "rate": _r(float(rate.get(d))), "rates": {m["date"]: m["rate"] for m in p}}
        if name == "now":
            path = p
    for m in path:
        m["odds"] = two_point(m["cum"])
    row = mk.loc[last]
    res = {"asof": last, "rate": _r(float(rate.get(last))), "path": path, "snaps": snaps,
           "chg12": chg.get(last), "y1": y1.get(last),
           "makam": {k: _r(float(v), 3) for k, v in row.items() if pd.notna(v)},
           "src": "בנק ישראל: תשואות המק\"מ ל-1 עד 12 חודשים (SECDWH) והריבית (BR)"}
    msg = f"ישראל: מק\"מ עד {last} · שינוי מגולם ב-12 חודשים {chg.get(last, float('nan')):+.0f} נ\"ב"
    return {"il_rexp_1y": y1, "il_rexp_chg": chg}, res, msg


def run() -> tuple[dict, str]:
    cfg = load()
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    out, msgs, failed = {**old}, [], []
    for key, fn in (("us", us_run), ("il", il_run)):
        try:
            ser, res, msg = fn(cfg[key])
            for sid, pts in ser.items():
                if pts:
                    merge_series(sid, pts)
            out[key] = res
            msgs.append(msg)
        except Exception as e:
            failed.append(f"{key.upper()}: {type(e).__name__} {str(e)[:100]}")
    if not msgs:
        raise ValueError("; ".join(failed))
    dump_json(OUT, out)
    return out, " · ".join(msgs) + (f" · חסרים: {'; '.join(failed)}" if failed else "")


def last_date(out: dict) -> str | None:
    return max((out.get(k, {}).get("asof") or "" for k in ("us", "il")), default=None) or None
