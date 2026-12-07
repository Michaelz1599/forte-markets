"""Israeli factor returns after the last month of JKP's Global Factor Data, rebuilt from Yahoo prices and annual statements.

JKP publish once a year (the current file ends in 12.2025). To show the factors up to today the dashboard adds these months,
built the way JKP build theirs, with fewer characteristics per theme:
  * each characteristic is sorted into thirds at the end of every month; breakpoints from the shares worth more than
    BP_MIN, every share worth more than INC_MIN is assigned; the factor is the top third minus the bottom third over the
    next month, value weighted with weights capped at CAP_USD (JKP's "capped value weights");
  * a theme is the average of its characteristics' factors (JKP average the factors of a theme cluster);
  * statements count from REPORT_LAG days after the fiscal year end (Israeli annual reports are due within 3 months),
    so a month only uses what was published by then; market values are today's TASE value scaled by the price.
The months where both exist are compared with JKP's own series (correlation), so the reader knows how close the
estimate tracks the original. The last month is month to date.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd

# JKP theme -> [(characteristic, +1 high is long / -1 low is long)]. Chosen among JKP's own characteristics of each theme
# by how well the result follows JKP's Israeli series in 2023-2025 (calibrate(), EXPO_CALIB=1, 7.12.2026: monthly
# correlation 0.6-0.9 by theme): net margin, ROE and sales to price are left out (they did not follow), gross profit to
# assets and leverage make quality (JKP's quality includes safety). The levels can differ more than the direction.
CHARS = {
    "value": [("ep", 1), ("bm", 1), ("dy", 1)],
    "momentum": [("r12_1", 1), ("r9_1", 1), ("r6_1", 1), ("hi52", 1)],
    "quality": [("gpa", 1), ("lev", -1)],
    "profitability": [("ope", 1), ("gpa", 1)],
    "profit_growth": [("dni", 1)],
    "low_risk": [("beta", -1), ("vol", -1), ("vol21", -1), ("rmax21", -1)],
    "size": [("mcap", -1)],
    "investment": [("ag", -1), ("bg", -1)],
    "low_leverage": [("lev", -1), ("atbe", -1)],
}
FIN_SKIP = {"roa", "nm", "gpa", "lev", "atbe", "ope"}   # not meaningful for banks and insurers (JKP lack most of them there too)
DESC = {"ep": "רווח למחיר", "bm": "הון למחיר", "dy": "תשואת דיבידנד", "sp": "מכירות למחיר", "r12_1": "תשואה 12–1 חודשים",
        "r9_1": "תשואה 9–1 חודשים", "r6_1": "תשואה 6–1 חודשים", "hi52": "מחיר ביחס לשיא 52 שבועות", "ope": "רווח תפעולי להון",
        "gpa": "רווח גולמי לנכסים", "vol21": "תנודתיות חודש אחרון", "rmax21": "העלייה היומית הגדולה בחודש", "bg": "צמיחת ההון העצמי",
        "atbe": "נכסים להון",
        "roe": "תשואה להון", "roa": "תשואה לנכסים", "nm": "שולי רווח נקי", "lev": "חוב לנכסים", "sg": "צמיחת הכנסות",
        "dni": "שינוי ברווח ביחס להון", "beta": "בטא (שנתיים, שבועי)", "vol": "תנודתיות (שנה, יומי)", "mcap": "שווי שוק",
        "ag": "צמיחת נכסים"}
BP_MIN = 1.5e9          # ₪: breakpoints from these shares (JKP: non-micro stocks)
INC_MIN = 1.0e8         # ₪: shares smaller than this are left out
CAP_USD = 13e9          # weight cap (about the NYSE 80th percentile JKP cap at)
REPORT_LAG = 91         # days from fiscal year end until the annual report counts
MIN_BP = 15             # fewer shares with data at the breakpoints -> no factor that month
FIRST = "2023-01"       # first holding month computed (the overlap with JKP starts here)


def _monthly(close: pd.DataFrame, div: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Month-end closes and monthly total returns (dividends over the previous month-end close, unit-checked)."""
    me = close.resample("ME").last()
    me.index = me.index.to_period("M")
    prev = me.shift(1)
    if div is not None and not div.empty:
        dm = div.reindex(columns=me.columns).fillna(0).resample("ME").sum()
        dm.index = dm.index.to_period("M")
        dm = dm.reindex(me.index).fillna(0)
        y = dm / prev
        y = y.where(y < 0.3, y / 100)          # a dividend quoted in agorot against a price in shekels
        y = y.where(y < 0.3, 0.0)
    else:
        y = 0.0
    tr = me / prev - 1 + y
    tr = tr.where(tr.abs() < 3)                # leftovers of unit jumps
    return me, tr


def _hist_at(hist: list[dict], t: pd.Timestamp) -> tuple[dict | None, dict | None]:
    """The latest annual statement published by t, and the one before it."""
    ok = [h for h in hist if pd.Timestamp(h["fy"]) + pd.Timedelta(days=REPORT_LAG) <= t]
    ok.sort(key=lambda h: h["fy"], reverse=True)
    h0 = ok[0] if ok else None
    h1 = next((h for h in ok[1:] if 300 <= (pd.Timestamp(h0["fy"]) - pd.Timestamp(h["fy"])).days <= 430), None) if h0 else None
    return h0, h1


def _div(a, b):
    return None if a is None or b is None or b == 0 or (isinstance(b, float) and math.isnan(b)) else a / b


def characteristics(t_end: pd.Timestamp, i: int, me, tri, wr, dr, bench_w, divs, mcap_now, last_px, fund, fx_t, fin=(), finx=True,
                    hi=None) -> pd.DataFrame:
    """One row per share: the characteristics known at the end of month i (t_end)."""
    rows = {}
    w = wr[wr.index <= t_end].iloc[-104:]
    betas = {}
    if bench_w in w:                     # beta of every share on up to 104 weekly returns (at least 52 shared weeks)
        b = w[bench_w]
        m = w.notna() & b.notna().values[:, None]
        n = m.sum()
        xw = w.where(m)
        bw = pd.DataFrame(np.repeat(b.values[:, None], w.shape[1], axis=1), index=w.index, columns=w.columns).where(m)
        cov = ((xw - xw.mean()) * (bw - bw.mean())).sum() / (n - 1)
        var = ((bw - bw.mean()) ** 2).sum() / (n - 1)
        betas = (cov / var).where((n >= 52) & (var > 0)).dropna().to_dict()
    d = dr[(dr.index <= t_end) & (dr.index > t_end - pd.Timedelta(days=365))]
    vol = d.std() * math.sqrt(252)
    dcount = d.count()
    d21 = d[d.index > t_end - pd.Timedelta(days=31)]
    vol21, rmax21, c21 = d21.std() * math.sqrt(252), d21.max(), d21.count()
    hi52 = (hi[hi.index <= t_end].iloc[-1] if hi is not None and (hi.index <= t_end).any() else None)
    d12 = divs[(divs.index > t_end - pd.DateOffset(years=1)) & (divs.index <= t_end)].sum() if divs is not None else None
    for s in me.columns:
        if s == bench_w:
            continue
        p = me[s].iloc[i]
        if p != p or not p or s not in mcap_now or not last_px.get(s):
            continue
        mc = mcap_now[s] * p / last_px[s]
        r = {"mcap": mc}
        if i >= 12:
            a, z = tri[s].iloc[i - 1], tri[s].iloc[i - 12]
            if a == a and z == z and z:
                r["r12_1"] = a / z - 1
        for k, lag in (("r6_1", 6), ("r9_1", 9)):
            if i >= lag:
                a, z = tri[s].iloc[i - 1], tri[s].iloc[i - lag]
                if a == a and z == z and z:
                    r[k] = a / z - 1
        if hi52 is not None and s in hi52 and hi52[s] == hi52[s] and hi52[s] > 0:
            r["hi52"] = p / hi52[s]
        if s in betas:
            r["beta"] = float(betas[s])
        if dcount.get(s, 0) >= 120:
            r["vol"] = float(vol[s])
        if c21.get(s, 0) >= 12:
            r["vol21"], r["rmax21"] = float(vol21[s]), float(rmax21[s])
        if d12 is not None and s in d12:
            y = float(d12[s]) / p
            r["dy"] = y if y < 0.3 else (y / 100 if y / 100 < 0.3 else None)
        f = fund.get(s, {})
        h0, h1 = _hist_at(f.get("hist", []), t_end)
        if h0:
            k = fx_t.get(f.get("fcur") or "ILS")
            ni, eq, ta, rev, debt = h0.get("ni"), h0.get("eq"), h0.get("ta"), h0.get("rev"), h0.get("debt")
            gp, oi = h0.get("gp"), h0.get("oi")
            if k and ni is not None:
                r["ep"] = ni * k / mc
            if k and eq and eq > 0:
                r["bm"] = eq * k / mc
            if k and rev and rev > 0:
                r["sp"] = rev * k / mc
            if ni is not None and eq and eq > 0:
                r["roe"] = ni / eq
            if oi is not None and eq and eq > 0:
                r["ope"] = oi / eq
            if gp is not None and ta:
                r["gpa"] = gp / ta
            if ni is not None and ta:
                r["roa"] = ni / ta
            if ni is not None and rev and rev > 0:
                r["nm"] = ni / rev
            if debt is not None and ta:
                r["lev"] = debt / ta
            if ta and eq and eq > 0:
                r["atbe"] = ta / eq
            if h1:
                if rev and h1.get("rev") and h1["rev"] > 0:
                    r["sg"] = rev / h1["rev"] - 1
                if ni is not None and h1.get("ni") is not None and h1.get("eq") and h1["eq"] > 0:
                    r["dni"] = (ni - h1["ni"]) / h1["eq"]
                if ta and h1.get("ta"):
                    r["ag"] = ta / h1["ta"] - 1
                if eq and eq > 0 and h1.get("eq") and h1["eq"] > 0:
                    r["bg"] = eq / h1["eq"] - 1
        if finx and s in fin:
            for c in FIN_SKIP:
                r.pop(c, None)
        rows[s] = r
    return pd.DataFrame.from_dict(rows, orient="index")


def factor_month(ch: pd.DataFrame, nxt: pd.Series, cap: float, bp_min: float = BP_MIN, inc_min: float = INC_MIN) -> tuple[dict, float | None]:
    """Long-short return of every characteristic over the next month, and the market (capped value weighted)."""
    ch = ch[ch["mcap"] >= inc_min]
    ok = nxt.reindex(ch.index).notna()
    ch, ret = ch[ok], nxt.reindex(ch.index)[ok]
    wt = ch["mcap"].clip(upper=cap)
    mkt = float((wt * ret).sum() / wt.sum()) if len(ch) and wt.sum() else None
    bp = ch["mcap"] >= bp_min
    out = {}
    for c in {c for v in CHARS.values() for c, _ in v}:
        if c not in ch:
            continue
        v = ch[c]
        ref = v[bp].dropna()
        if len(ref) < MIN_BP:
            continue
        lo, hi = ref.quantile(1 / 3), ref.quantile(2 / 3)
        top, bot = v >= hi, v <= lo
        if top.sum() < 3 or bot.sum() < 3:
            continue
        rt = (wt[top] * ret[top]).sum() / wt[top].sum()
        rb = (wt[bot] * ret[bot]).sum() / wt[bot].sum()
        out[c] = float(rt - rb)
    return out, mkt


def build(close: pd.DataFrame, div: pd.DataFrame, bench_y: str, usd: pd.Series | None, mcap_now: dict, fund: dict,
          jkp: dict | None, fin=(), cfg: dict | None = None, chars: dict | None = None) -> dict | None:
    """close/div: daily, one column per share (and the benchmark); mcap_now: ₪ market value today.
    Returns {months, themes{id: [r]}, mkt, partial, asof, corr{id: [rho, n]}, chars, method} or None."""
    if close is None or close.empty or len(close) < 400:
        return None
    cfg = {"bp_min": BP_MIN, "inc_min": INC_MIN, "cap_usd": CAP_USD, "finx": True, **(cfg or {})}
    CH = chars or CHARS
    close = close.sort_index()
    hi = close.rolling("365D", min_periods=150).max()
    me, tr = _monthly(close, div)
    tri = (1 + tr.fillna(0)).cumprod()
    tri = tri.where(me.notna())
    wk = close.resample("W-FRI").last()
    wr = wk.pct_change(fill_method=None)
    # daily returns share by share (TASE traded Sunday-Thursday until 2026, the joint calendar has empty days)
    dr = pd.concat({c: close[c].dropna().pct_change() for c in close.columns}, axis=1).reindex(close.index)
    dr = dr.where(dr.abs() < 0.6)
    last_px = {s: float(close[s].dropna().iloc[-1]) for s in close.columns if close[s].notna().any()}
    divs = div if div is not None and not div.empty else None
    usd_m = None
    if usd is not None and not usd.dropna().empty:
        usd_m = usd.dropna().resample("ME").last()
        usd_m.index = usd_m.index.to_period("M")
    months, res, mk = [], {k: [] for k in CH}, []
    per_char = {}
    first = pd.Period(FIRST, "M")
    for i in range(1, len(me.index)):
        hold = me.index[i]
        if hold < first:
            continue
        form = me.index[i - 1]
        t_end = form.to_timestamp(how="end").normalize()
        fxv = float(usd_m.get(form, np.nan)) if usd_m is not None else np.nan
        fx_t = {"ILS": 1.0, "ILA": 0.01, "USD": fxv if fxv == fxv else None}
        cap = cfg["cap_usd"] * (fx_t["USD"] or 3.7)
        ch = characteristics(t_end, i - 1, me, tri, wr, dr, bench_y, divs, mcap_now, last_px, fund, fx_t, fin, cfg["finx"], hi)
        if ch.empty:
            continue
        fm, mkt = factor_month(ch, tr.iloc[i], cap, cfg["bp_min"], cfg["inc_min"])
        months.append(str(hold))
        mk.append(None if mkt is None else round(mkt, 5))
        for c, v in fm.items():
            per_char.setdefault(c, {})[str(hold)] = v
        for th, cs in CH.items():
            v = [fm[c] if sign > 0 else -fm[c] for c, sign in cs if c in fm]
            res[th].append(round(float(np.mean(v)), 5) if v else None)
    if not months:
        return None
    last_day = close.index[-1].date()
    partial = pd.Period(last_day, "M") == pd.Period(months[-1], "M") and \
        last_day < (pd.Period(months[-1], "M").to_timestamp(how="end").date() - dt.timedelta(days=3))
    # agreement with JKP where both exist
    corr = {}
    if jkp:
        jm = {m: k for k, m in enumerate(jkp["months"])}
        for th in CH:
            a, b = [], []
            for k, m in enumerate(months):
                if m in jm and res[th][k] is not None:
                    x = jkp["series"].get(th, [None] * len(jkp["months"]))[jm[m]]
                    if x is not None:
                        a.append(res[th][k]); b.append(x)
            if len(a) >= 12:
                corr[th] = [round(float(np.corrcoef(a, b)[0, 1]), 2), len(a),
                            round(float(np.mean(a) * 12), 4), round(float(np.mean(b) * 12), 4)]
        a, b = [], []
        for k, m in enumerate(months):
            if m in jm and mk[k] is not None:
                a.append(mk[k]); b.append(jkp["mkt"]["r"][jm[m]])
        if len(a) >= 12:
            corr["mkt"] = [round(float(np.corrcoef(a, b)[0, 1]), 2), len(a), round(float(np.mean(a) * 12), 4), round(float(np.mean(b) * 12), 4)]
    return {"months": months, "themes": res, "mkt": mk, "partial": bool(partial), "asof": last_day.isoformat(), "corr": corr,
            "chars": {th: [[c, s, DESC[c]] for c, s in cs] for th, cs in CH.items()},
            "method": {**cfg, "lag": REPORT_LAG, "first": FIRST}, "_char": per_char}


def calibrate(close, div, bench_y, usd, mcap_now, fund, jkp, fin, log) -> None:
    """Agreement with JKP for a few universe settings, and of every characteristic with its JKP theme (logged only)."""
    grid = [{"bp_min": b, "inc_min": i, "cap_usd": 13e9, "finx": True} for b in (1.5e9, 3e9) for i in (1e8, 5e8, 1.5e9)]
    for g in grid:
        o = build(close, div, bench_y, usd, mcap_now, fund, jkp, fin, g)
        if not o:
            continue
        cs = {k: v[0] for k, v in o["corr"].items() if k != "mkt"}
        log(f"calib {g}: mean corr {np.mean(list(cs.values())):.3f} · " + " ".join(f"{k}={v:.2f}" for k, v in cs.items())
            + " · annual ours/JKP " + " ".join(f"{k}={v[2]*100:.0f}/{v[3]*100:.0f}" for k, v in o["corr"].items()))
    o = build(close, div, bench_y, usd, mcap_now, fund, jkp, fin)
    jm = {m: k for k, m in enumerate(jkp["months"])}
    every = {"value": ["ep", "bm", "dy", "sp"], "momentum": ["r12_1", "r9_1", "r6_1", "hi52"], "quality": ["roe", "roa", "lev", "gpa", "atbe"],
             "profitability": ["roe", "roa", "ope", "gpa", "nm"], "profit_growth": ["sg", "dni"], "low_risk": ["beta", "vol", "vol21", "rmax21"],
             "size": ["mcap"], "investment": ["ag", "bg"], "low_leverage": ["lev", "atbe"]}
    sg = {"lev": -1, "atbe": -1, "beta": -1, "vol": -1, "vol21": -1, "rmax21": -1, "mcap": -1, "ag": -1, "bg": -1}
    for th, names in every.items():
        cs = [(c, sg.get(c, 1)) for c in names]
        out = []
        for c, sign in cs:
            pc = o["_char"].get(c, {})
            a = [sign * pc[m] for m in o["months"] if m in pc and m in jm and jkp["series"][th][jm[m]] is not None]
            b = [jkp["series"][th][jm[m]] for m in o["months"] if m in pc and m in jm and jkp["series"][th][jm[m]] is not None]
            if len(a) >= 12:
                out.append(f"{c}={np.corrcoef(a, b)[0, 1]:.2f}({len(a)})")
        log(f"calib chars {th}: " + " ".join(out))
