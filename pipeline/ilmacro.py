"""Forte's Israeli version of the Variant Perception section (Macro tab, Israel view).

VP publish no Israeli numbers, and the US ones on the site are read off their monthly report. This builds the same two
ideas from Israeli data the site already keeps, as Forte's own model:

1. The 10-year Israeli government bond against a fair value: a regression of the monthly 10-year yield (FRED/OECD) on
   the Bank of Israel rate, one-year inflation expectations (Bank of Israel) and the US 10-year yield. Like VP, two
   windows: the last 10 years (the main one) and the last 15 years. gap = yield - model (percentage points).
2. A macro risk index for Israel, 0-100, from VP's four pillars. Every input is ranked against its own last 10 years
   (at least 5), signed so that a high rank is good for risk assets; a pillar is the average of its inputs and the
   index the average of the pillars (at least 3 of 4):
     liquidity  - the Israel-US 10-year spread, the shekel against its 200-day average (a weak shekel is worse)
     growth     - the acceleration of real GDP, the change in unemployment over 6 months (lower is better)
     inflation  - the change in annual CPI inflation over 6 months, the distance of expectations from 2%
     policy     - the real policy rate, the change the money market prices for the next 12 months, the change in the
                  Bank of Israel rate over 6 months (cuts are easier money)
   The pipeline also measures how TA-35 did in the 6 and 12 months after each reading, so the site can say how much
   (or how little) the index has told in the past.
Writes the series il_fv10_gap, il_fv10, il_fv10_15, il_mri and il_mri_{liq,gro,inf,pol}, and data/derived/il_models.json.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd

from .common import ROOT, dump_json, read_series, write_series

OUT = ROOT / "data" / "derived" / "il_models.json"
WIN = (("10", 120), ("15", 180))           # fair value windows, months; the first is the main one
PILLARS = {
    "liq": ("נזילות ותנאים פיננסיים", [("liq_spr", "הפער מול אג\"ח ארה\"ב ל-10 שנים", -1), ("liq_fx", "השקל מול ממוצע 200 יום", -1)]),
    "gro": ("צמיחה", [("gro_acc", "תאוצת הצמיחה (תמ\"ג)", 1), ("gro_un", "שינוי באבטלה, 6 חודשים", -1)]),
    "inf": ("אינפלציה", [("inf_chg", "שינוי באינפלציה השנתית, 6 חודשים", -1), ("inf_lvl", "מרחק הציפיות מ-2%", -1)]),
    "pol": ("מדיניות מוניטרית", [("pol_real", "הריבית הריאלית", -1), ("pol_exp", "השינוי בריבית שהשוק מתמחר לשנה", -1),
                                 ("pol_chg", "שינוי בריבית בנק ישראל, 6 חודשים", -1)]),
}
RANK_WIN, RANK_MIN = 120, 60


def _s(sid: str) -> pd.Series:
    s = pd.Series(read_series(sid), dtype=float)
    if s.empty:
        return s
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def _m(sid: str, how: str = "mean") -> pd.Series:
    s = _s(sid)
    return getattr(s.resample("MS"), how)() if len(s) else s


def _boi() -> pd.Series:
    s = _s("boi_rate")       # the rate at each decision: carried over every day, then the month's average
    return s.resample("D").ffill().resample("MS").mean() if len(s) else s


def _pts(s: pd.Series, d: int = 2) -> dict[str, float]:
    return {k.strftime("%Y-%m-%d"): round(float(v), d) for k, v in s.dropna().items() if math.isfinite(v)}


def fair_value() -> tuple[dict, dict]:
    df = pd.concat({"y": _m("il_10y"), "boi": _boi(), "exp": _m("il_exp1y"), "us": _m("ust10y")}, axis=1, sort=True).dropna()
    if len(df) < WIN[0][1]:
        raise ValueError(f"10-year model: only {len(df)} months with all four series")
    X = np.column_stack([np.ones(len(df)), df["boi"], df["exp"], df["us"]])
    series, meta = {}, {"models": []}
    for k, (name, w) in enumerate(WIN):
        d = df.iloc[-w:]
        Xw = X[-w:]
        b, *_ = np.linalg.lstsq(Xw, d["y"].to_numpy(), rcond=None)
        res = d["y"].to_numpy() - Xw @ b
        fv = pd.Series(X @ b, index=df.index)
        series["il_fv10" if k == 0 else "il_fv10_15"] = _pts(fv)
        if k == 0:
            gap = df["y"] - fv
            series["il_fv10_gap"] = _pts(gap)
            # how the gap of the main model, re-estimated each month on the 10 years before it, lined up with the
            # yield's move over the next 12 months (no look-ahead)
            oos = {}
            for i in range(w, len(df)):
                bi, *_ = np.linalg.lstsq(X[i - w:i], df["y"].to_numpy()[i - w:i], rcond=None)
                oos[df.index[i]] = df["y"].iloc[i] - X[i] @ bi
            g = pd.Series(oos)
            fut = (df["y"].shift(-12) - df["y"]).reindex(g.index)
            j = pd.concat([g, fut], axis=1).dropna()
            meta["oos"] = {"corr12": round(float(j.iloc[:, 0].corr(j.iloc[:, 1])), 2) if len(j) > 24 else None, "n": len(j),
                           "from": j.index[0].strftime("%Y-%m") if len(j) else None}
        meta["models"].append({"win": name, "from": d.index[0].strftime("%Y-%m"), "to": d.index[-1].strftime("%Y-%m"),
                               "coef": {"c": round(float(b[0]), 3), "boi": round(float(b[1]), 3), "exp": round(float(b[2]), 3), "us": round(float(b[3]), 3)},
                               "r2": round(float(1 - res.var() / d["y"].var()), 3), "sd": round(float(res.std()), 3),
                               "fv": round(float(fv.iloc[-1]), 2)})
    last = df.iloc[-1]
    meta["last"] = {"month": df.index[-1].strftime("%Y-%m"), "y": round(float(last["y"]), 2), "boi": round(float(last["boi"]), 2),
                    "exp": round(float(last["exp"]), 2), "us": round(float(last["us"]), 2)}
    return series, meta


def rank_pct(s: pd.Series, win: int = RANK_WIN, minp: int = RANK_MIN) -> pd.Series:
    """Each month's value as a percentile (0-100) of its own last `win` months (ties count half)."""
    s = s.dropna()
    v = s.to_numpy()
    out = {}
    for i in range(len(v)):
        w = v[max(0, i - win + 1):i + 1]
        if len(w) >= minp:
            out[s.index[i]] = float((w < v[i]).mean() * 100 + (w == v[i]).mean() * 50)
    return pd.Series(out, dtype=float)


def inputs() -> dict[str, pd.Series]:
    boi, exp, cpi = _boi(), _m("il_exp1y"), _m("il_cpi_yoy", "last")
    un = _m("il_unemp")
    return {"liq_spr": _m("il_spread"), "liq_fx": _m("usdils_dev"),
            "gro_acc": _s("il_gdp_acc").resample("MS").last().ffill(limit=2) if len(_s("il_gdp_acc")) else pd.Series(dtype=float),   # a quarter on its months
            "gro_un": un - un.shift(6), "inf_chg": cpi - cpi.shift(6), "inf_lvl": (exp - 2).abs(),
            "pol_real": boi - exp, "pol_exp": _m("il_rexp_chg"), "pol_chg": boi - boi.shift(6)}


def risk_index() -> tuple[dict, dict]:
    raw = inputs()
    pil, comp_last = {}, {}
    for p, (_, items) in PILLARS.items():
        parts = []
        for cid, label, sign in items:
            s = raw.get(cid)
            if s is None or s.dropna().empty:
                continue
            r = rank_pct(s)
            r = r if sign > 0 else 100 - r
            parts.append(r.rename(cid))
            if len(r):
                comp_last[cid] = {"label": label, "pct": round(float(r.iloc[-1]), 0), "month": r.index[-1].strftime("%Y-%m"),
                                  "raw": round(float(s.dropna().iloc[-1]), 3)}
        if parts:
            pil[p] = pd.concat(parts, axis=1, sort=True)
    # an input published less often (GDP is quarterly) keeps its last reading until the next one, up to 6 months
    end = max(x.index.max() for x in pil.values())
    pil = {p: x.reindex(x.index.union(pd.date_range(x.index.min(), end, freq="MS"))).ffill(limit=6).mean(axis=1) for p, x in pil.items()}
    pdf = pd.concat(pil, axis=1, sort=True)
    idx = pdf.mean(axis=1)[pdf.notna().sum(axis=1) >= 3]
    if idx.empty:
        raise ValueError("macro risk index: fewer than 3 pillars")
    series = {"il_mri": _pts(idx, 1), **{f"il_mri_{p}": _pts(pdf[p].dropna(), 1) for p in pdf.columns}}
    # what TA-35 did after: average return over the next 6 and 12 months by the index's zone
    ta = _s("ta35_px")
    back = {}
    if len(ta):
        tm = ta.resample("MS").last()
        for h in (6, 12):
            f = (tm.shift(-h) / tm - 1).reindex(idx.index)
            j = pd.concat([idx, f], axis=1, sort=True).dropna()
            j.columns = ["i", "f"]
            zone = lambda m: {"n": int(m.sum()), "avg": round(float(j["f"][m].mean()), 4) if m.any() else None}
            back[str(h)] = {"corr": round(float(j["i"].corr(j["f"])), 2) if len(j) > 24 else None, "n": len(j),
                            "from": j.index[0].strftime("%Y-%m") if len(j) else None,
                            "hi": zone(j["i"] >= 60), "mid": zone((j["i"] > 40) & (j["i"] < 60)), "lo": zone(j["i"] <= 40)}
    at = pdf.loc[idx.index[-1]]
    meta = {"pillars": {p: {"name": PILLARS[p][0], "last": round(float(at[p]), 0) if p in at and pd.notna(at[p]) else None,
                            "items": [c for c, _, _ in PILLARS[p][1]]} for p in PILLARS},
            "inputs": comp_last, "last": {"month": idx.index[-1].strftime("%Y-%m"), "v": round(float(idx.iloc[-1]), 1)},
            "from": idx.index[0].strftime("%Y-%m"), "after": back, "rank": {"win": RANK_WIN, "min": RANK_MIN}}
    return series, meta


def run() -> tuple[dict, str]:
    fv_s, fv_m = fair_value()
    ri_s, ri_m = risk_index()
    for sid, pts in {**fv_s, **ri_s}.items():
        write_series(sid, pts)
    out = {"built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"), "fv": fv_m, "mri": ri_m}
    dump_json(OUT, out)
    m0 = fv_m["models"][0]
    gap = fv_m["last"]["y"] - m0["fv"]
    return out, (f"10 שנים: תשואה {fv_m['last']['y']}% מול מודל {m0['fv']}% ({gap:+.2f}, R² {m0['r2']}) נכון ל-{fv_m['last']['month']}; "
                 f"מדד סיכון מאקרו {ri_m['last']['v']} ({ri_m['last']['month']})")
