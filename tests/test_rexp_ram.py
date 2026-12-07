"""Rate expectations (pipeline/rexp.py), RAM prices (pipeline/ram.py) and the candles of an equal-weight basket."""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

from pipeline import markets, ram, rexp

FIX = Path(__file__).parent / "fixtures"


def test_two_point_splits_between_steps():
    o = rexp.two_point(25.4)
    assert o[0]["bp"] == 25 and abs(o[0]["p"] - 0.984) < 1e-3 and o[1]["bp"] == 50
    o = rexp.two_point(-10)                      # a 40% chance of a cut
    assert {x["bp"]: x["p"] for x in o} == {0: 0.6, -25: 0.4}
    assert rexp.two_point(0) == [{"bp": 0, "p": 1.0}]


def test_us_path_fedwatch_method():
    """EFFR 3.88, a hike to 4.13 priced fully at a meeting on the 9th of a 31-day month, then flat."""
    zq = pd.DataFrame({"2026-12": [100 - (9 * 3.88 + 22 * 4.13) / 31], "2027-01": [100 - 4.13], "2027-02": [100 - 4.13]}, index=["2026-12-03"])
    effr = pd.Series({"2026-12-02": 3.88})
    lower = pd.Series({"2026-12-02": 3.75})
    p = rexp.us_paths(zq, effr, lower, ["2026-10-28", "2026-12-09", "2027-01-27"], "2026-12-03")
    assert [m["date"] for m in p["path"]] == ["2026-12-09", "2027-01-27"]
    assert abs(p["path"][0]["rate"] - 4.13) < 1e-6 and abs(p["path"][0]["move"] - 25) < 0.05
    # the January meeting is late in the month and February has none: its rate is February's average
    assert abs(p["path"][1]["rate"] - 4.13) < 1e-6 and abs(p["path"][1]["cum"] - 25) < 0.05
    assert abs(p["spread"] - 0.13) < 1e-9


def test_il_curve_recovers_the_slope():
    """A makam curve whose forwards fall 50 bp over the year: the fit gives about -50 bp."""
    days = pd.date_range("2026-11-02", periods=8, freq="B").strftime("%Y-%m-%d")
    t = np.arange(1, 13) / 12
    fwd_inst = lambda x: 3.10 - 0.50 * x                         # instantaneous forward, continuously compounded %
    y_cc = np.array([np.mean(fwd_inst(np.linspace(0, x, 200))) for x in t])
    y = (np.expm1(y_cc / 100) * 100)
    mk = pd.DataFrame([y] * len(days), index=days, columns=[str(m) for m in range(1, 13)])
    cur = rexp.il_curves(mk, 5, 2)
    b = cur[days[-1]]
    assert abs((rexp._fwd(b, 1.0) - rexp._fwd(b, 0.0)) * 100 + 50) < 1.0
    on = days[-1]                                                              # 2026-11-11
    mtg = [["2026-11-10", "2026-11-12"], ["2026-11-23", "2026-11-26"], ["2027-07-05", "2027-07-08"], ["2027-11-22", "2027-11-25"]]
    path = rexp.il_path(b, 3.25, on, mtg)
    assert [m["date"] for m in path] == ["2026-11-23", "2027-07-05"]          # after the day, and within the curve's year
    for m in path:
        t = (pd.Timestamp(m["eff"]) - pd.Timestamp(on)).days / 365.25
        assert abs(m["cum"] + 50 * t) < 3 and abs(m["rate"] - (3.25 - 0.5 * t)) < 0.03


def test_dramexchange_parser():
    got = ram.parse_home((FIX / "dramexchange_home.html").read_text(encoding="utf-8"))
    d5 = got["spot:475"]
    assert d5["name"].startswith("DDR5 16Gb") and d5["avg"] == 57.1 and d5["chg"] == -1.27 and d5["date"] == "2026-12-07"
    assert got["spot:473"]["avg"] == 73.25 and got["spot:471"]["lo"] == 24.0
    assert got["module:21"]["avg"] == 1565.0 and got["module:21"]["date"] == "2026-11-30" and got["module:21"]["chg"] == -4.86
    assert ram._stamp("Last Update: Dec.7 2026    14:40 (GMT+8)") == "2026-12-07"


def test_basket_candles_enclose_open_and_close():
    idx = [f"2026-01-{d:02d}" for d in range(1, 31)]
    rng = np.random.default_rng(3)
    c = pd.DataFrame(100 * np.cumprod(1 + rng.normal(0, 0.02, (30, 4)), axis=0), index=idx, columns=list("ABCD"))
    o = c.shift(1) * (1 + rng.normal(0, 0.005, (30, 4)))
    h = pd.concat([c, o]).groupby(level=0).max() * 1.01
    lo = pd.concat([c, o]).groupby(level=0).min() * 0.99
    ohl = {"open": o, "high": h, "low": lo}
    px = c.copy()
    px["B:X"] = markets.basket_index(px, list("ABCD"))
    bk = markets.basket_ohl(px, ohl, "B:X", list("ABCD"))
    df = pd.DataFrame({"o": bk["open"], "h": bk["high"], "l": bk["low"], "c": px["B:X"]}).dropna()
    assert len(df) == 28          # from the third day: the basket starts on the second (its first return)
    assert (df.h >= df[["o", "c"]].max(axis=1) - 1e-9).all() and (df.l <= df[["o", "c"]].min(axis=1) + 1e-9).all()
    # the open is the previous level times the members' average open over their previous close
    d, p = idx[5], idx[4]
    want = px.at[p, "B:X"] * float((o.loc[d] / c.loc[p]).mean())
    assert math.isclose(df.at[d, "o"], want, rel_tol=1e-9)
