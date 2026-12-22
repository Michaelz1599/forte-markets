"""Statistics tab (pipeline/stats.py): annualized volatility, its coverage rules, split rescaling, and the page's copy of
the rolling calculation."""
import datetime as dt
import json
import re
import shutil
import subprocess

import numpy as np
import pandas as pd
import pytest

from pipeline import stats
from pipeline.common import ROOT


def _days(start: str, n: int, weekdays=(0, 1, 2, 3, 4)) -> list[str]:
    out, d = [], dt.date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() in weekdays:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _prices(rets: np.ndarray, idx: list[str], p0: float = 100.0) -> pd.Series:
    return pd.Series(p0 * np.exp(np.cumsum(rets)), index=idx)


def test_log_returns_span_missing_days():
    c = pd.DataFrame({"a": [100, np.nan, 121, 0, 133.1]}, index=_days("2026-01-05", 5))
    r = stats.log_returns(c)["a"]
    assert np.isnan(r.iloc[0]) and np.isnan(r.iloc[1]) and np.isnan(r.iloc[3])   # no close (and a zero is no close)
    assert r.iloc[2] == pytest.approx(np.log(1.21))                             # spans the missing day
    assert r.iloc[4] == pytest.approx(np.log(1.1))


def test_sigma_is_annualized_by_returns_per_year():
    """A constant daily σ of 1% over 252 sessions a year is 15.87% a year. With one weekday missing from the data
    (like Yahoo's TASE bars without Sundays) the merged returns carry two days of variance, and returns-per-year still
    gives the right annual figure, where √252 would overstate it by ~12%."""
    rng = np.random.default_rng(3)
    idx = _days("2022-01-03", 1300)
    true = 0.01 * np.sqrt(252) * 100
    full = _prices(rng.normal(0, 0.01, len(idx)), idx)
    no_mon = full[[dt.date.fromisoformat(d).weekday() != 0 for d in idx]]      # drop Mondays: Tuesday spans two days
    for s in (full, no_mon):
        sig = stats.rolling_sigma(stats.log_returns(s.to_frame("x")), 1095)["x"].dropna()
        assert sig.iloc[-1] == pytest.approx(true, rel=0.06)
    r = stats.log_returns(no_mon.to_frame("x"))["x"].dropna().iloc[-600:]
    naive = r.std() * np.sqrt(252) * 100
    assert naive / true > 1.08


def test_sigma_matches_plain_formula_on_full_data():
    """With a session every weekday the value equals stdev × √(N/T) over the window's returns, by hand."""
    rng = np.random.default_rng(5)
    idx = _days("2024-01-01", 600)
    c = pd.DataFrame({"x": _prices(rng.normal(0, 0.02, 600), idx)})
    sig = stats.rolling_sigma(stats.log_returns(c), 91)["x"]
    last = idx[-1]
    start = (dt.date.fromisoformat(last) - dt.timedelta(days=91)).isoformat()
    r = np.log(c["x"] / c["x"].shift(1))
    w = r[(r.index > start)]
    assert sig.iloc[-1] == pytest.approx(w.std(ddof=1) * np.sqrt(len(w) / (91 / 365.25)) * 100, rel=1e-9)


def test_coverage_rules():
    rng = np.random.default_rng(7)
    idx = _days("2024-01-01", 400)
    c = pd.DataFrame({"old": _prices(rng.normal(0, .02, 400), idx), "ipo": _prices(rng.normal(0, .02, 400), idx),
                      "thin": _prices(rng.normal(0, .02, 400), idx)})
    c.loc[c.index < idx[350], "ipo"] = np.nan                      # listed 50 sessions before the end
    c.loc[c.index[::3], "thin"] = np.nan                          # trades on 2 of 3 days: still counted (>= 50%)
    sig = stats.rolling_sigma(stats.log_returns(c), 91).iloc[-1]
    assert np.isfinite(sig["old"]) and np.isfinite(sig["thin"])
    assert np.isnan(sig["ipo"])                                    # its history starts inside the window
    c2 = c.copy()
    c2.loc[c2.index[-60:][::4].append(c2.index[-60:][1::4]).append(c2.index[-60:][2::4]), "thin"] = np.nan
    assert np.isnan(stats.rolling_sigma(stats.log_returns(c2), 91).iloc[-1]["thin"])   # < 50% of the days
    # the first window is empty until it lies entirely inside the history
    s = stats.rolling_sigma(stats.log_returns(c[["old"]]), 91)["old"]
    first = s.first_valid_index()
    assert (dt.date.fromisoformat(first) - dt.date.fromisoformat(idx[0])).days >= 91 - stats.FIRST_SLACK


def test_no_trade_days_are_dropped():
    idx = _days("2026-03-02", 6)
    c = pd.DataFrame({"a": [100.0, 100, 100, 104, 104, 103]}, index=idx)
    v = pd.DataFrame({"a": [5.0, np.nan, 0, 7, 9, np.nan]}, index=idx)
    out = stats.drop_no_trade(c, v)["a"]
    # day 2 and 3: same close and no volume -> blank; day 5: same close but traded -> kept; day 6 moved -> kept
    assert out.isna().tolist() == [False, True, True, False, False, False]


def test_one_day_moves_flags_a_dominant_jump():
    rng = np.random.default_rng(11)
    idx = _days("2025-01-01", 300)
    r = rng.normal(0, .01, 300)
    r[-30] = np.log(16)                                          # an unadjusted 1:16 reverse split
    c = pd.DataFrame({"j": _prices(r, idx), "ok": _prices(rng.normal(0, .01, 300), idx)})
    rr = stats.log_returns(c)
    f = stats.one_day_moves(rr, idx[-1], 91)
    assert list(f) == ["j"] and f["j"][0] == idx[-30] and f["j"][1] == pytest.approx(1500.0) and f["j"][2] >= 90


def test_split_rescale():
    idx = _days("2026-01-05", 40)
    old = pd.DataFrame({"S": np.r_[np.full(30, 200.0), np.full(10, 100.0)], "T": np.full(40, 50.0)}, index=idx)
    # Yahoo after a 2:1 split on day 30: the whole history is halved; T unchanged
    new = pd.DataFrame({"S": np.full(15, 100.0), "T": np.full(15, 50.0)}, index=idx[25:])
    cur = old.copy()
    rep = stats.rescale_for_splits(cur, new)
    assert rep == {"S": 2.0}
    assert (cur.loc[cur.index < idx[25], "S"] == 100.0).all() and (cur["T"] == 50.0).all()


def test_us_files_by_year(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "PRICES", tmp_path)
    idx = ["2025-12-30", "2025-12-31", "2026-01-02"]
    c = pd.DataFrame({"A": [1.0, 2.0, 3.0], "B": [np.nan, np.nan, 5.0]}, index=idx)
    assert stats.write_us(c) == ["2025", "2026"]
    assert stats.write_us(c) == []                                  # unchanged content is not rewritten
    back = stats.read_us()
    assert back.index.tolist() == idx and back.loc["2026-01-02", "B"] == 5.0 and "B" not in pd.read_csv(tmp_path / "us_close_2025.csv").columns


def test_payload_shape():
    rng = np.random.default_rng(2)
    idx = _days("2022-01-03", 1250)
    c = pd.DataFrame({f"S{i}": _prices(rng.normal(0, .01 * (1 + i % 5), 1250), idx) for i in range(40)})
    info = {f"S{i}": {"n": f"Stock {i}", "sec": "Tech" if i % 2 else "Energy", "g": "", "sp": int(i < 10), "cap": 100.0 * i} for i in range(40)}
    out = stats.compute(c, info, "us", "sp")
    json.dumps(out, allow_nan=False)                               # the site writer refuses NaN
    ix = {k: i for i, k in enumerate(out["cols"])}
    assert len(out["rows"]) == 40 and all(r[ix["v_y1"]] is not None for r in out["rows"])
    assert [w["k"] for w in out["windows"]] == ["m1", "m3", "m6", "y1", "y3"]
    assert len(out["cal"]) == 1250 and len(out["hist"]["t"]) == len(out["hist"]["med"]["m1"])
    # each group sits at its true annual σ (1%..5% a day = 15.9%..79.4% a year), within the sampling error of a year
    v = pd.Series({r[0]: r[ix["v_y1"]] for r in out["rows"]})
    grp = v.groupby([int(s[1:]) % 5 for s in v.index]).median()
    np.testing.assert_allclose(grp.to_numpy(), [0.01 * k * np.sqrt(252) * 100 for k in range(1, 6)], rtol=0.06)


def _js_block():
    page = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"// stv-calc:begin[^\n]*\n([\s\S]*?)// stv-calc:end", page)
    assert m, "the rolling-σ block is missing from web/index.html"
    return m.group(1)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_rolling_sigma_equals_the_pipeline(tmp_path):
    rng = np.random.default_rng(9)
    idx = _days("2022-01-03", 900, weekdays=(0, 1, 2, 3))          # 4 sessions a week, like Yahoo's old TASE bars
    c = pd.DataFrame({"a": _prices(rng.normal(0, .02, 900), idx), "b": _prices(rng.standard_t(3, 900) * .015, idx)})
    c.loc[c.index[:200], "b"] = np.nan                              # listed later
    c.loc[c.index[300:900:5], "b"] = np.nan                         # and days without trades
    epoch = dt.date(1970, 1, 1)
    cal = [(dt.date.fromisoformat(d) - epoch).days for d in idx]
    data = {"cal": cal, "s": {}}
    for k in c.columns:
        x = c[k].to_numpy(dtype=float)
        i0 = int(np.flatnonzero(np.isfinite(x))[0])
        data["s"][k] = {"i0": i0, "c": [None if not np.isfinite(v) else float(v) for v in x[i0:]]}
    (tmp_path / "in.json").write_text(json.dumps(data))
    js = _js_block() + """
const fs = require('fs'); const d = JSON.parse(fs.readFileSync(process.argv[2]));
const out = {};
for (const [k, s] of Object.entries(d.s)) { out[k] = {}; for (const days of [30, 91, 182, 365]) out[k][days] = stvRoll(d.cal, s.i0, s.c, days, 0.5, 5); }
fs.writeFileSync(process.argv[3], JSON.stringify(out));
"""
    (tmp_path / "t.js").write_text(js)
    subprocess.run(["node", str(tmp_path / "t.js"), str(tmp_path / "in.json"), str(tmp_path / "out.json")], check=True)
    out = json.loads((tmp_path / "out.json").read_text())
    r = stats.log_returns(c)
    for days in (30, 91, 182, 365):
        py = stats.rolling_sigma(r, days, min_cover=0.5)
        for k in c.columns:
            js_v = np.array([np.nan if v is None else v for v in out[k][str(days)]], dtype=float)
            py_v = py[k].to_numpy(dtype=float)
            assert np.array_equal(np.isnan(js_v), np.isnan(py_v)), (k, days)
            ok = ~np.isnan(py_v)
            assert ok.sum() > 100
            np.testing.assert_allclose(js_v[ok], py_v[ok], rtol=1e-7)


def test_il_session_cut():
    idx = ["2026-12-16", "2026-12-17", "2026-12-18"]
    c = pd.DataFrame({"a": [1.0, 2.0, 3.0]}, index=idx)
    t = dt.datetime(2026, 12, 18, 9, 0, tzinfo=dt.timezone.utc)             # Friday 11:00 Israel time: live bar
    assert stats.il_session_cut(c, t).index[-1] == "2026-12-17"
    t = dt.datetime(2026, 12, 18, 13, 0, tzinfo=dt.timezone.utc)            # Friday 15:00: after the short session
    assert stats.il_session_cut(c, t).index[-1] == "2026-12-18"


def test_self_ratio_against_own_median():
    idx = _days("2023-01-02", 900)
    roll = pd.DataFrame({"a": np.r_[np.full(899, 20.0), 30.0], "b": np.r_[np.full(899, 40.0), 20.0], "short": np.r_[np.full(800, np.nan), np.full(100, 25.0)]}, index=idx)
    x = stats.self_ratio(roll, idx[-1])
    assert x["a"] == pytest.approx(1.5) and x["b"] == pytest.approx(0.5)
    assert np.isnan(x["short"])                                   # fewer than SELF_MIN values of its own history
