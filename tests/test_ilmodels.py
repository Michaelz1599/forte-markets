"""Put/Call of the TA-35 options, Forte's Israeli macro models and the JKP estimate months, on synthetic data."""
import datetime as dt
import json

import pandas as pd

from pipeline import ilmacro, ilpc, jkp


def test_pc_series_five_trading_days_and_open_interest():
    r = {"2026-12-01": {"n": 5, "cv": 100, "pv": 80, "coi": 10, "poi": 12}, "2026-12-02": {"n": 5, "cv": 100, "pv": 120, "coi": 10, "poi": 11},
         "2026-12-03": {"n": 0}, "2026-12-04": {"n": 5, "cv": 50, "pv": 50, "coi": 10, "poi": 9},
         "2026-12-07": {"n": 5, "cv": 100, "pv": 100, "coi": 10, "poi": 10}, "2026-12-08": {"n": 5, "cv": 150, "pv": 100, "coi": 10, "poi": 13}}
    s = ilpc.series(r)
    assert s["il_pc5"] == {"2026-12-08": 0.9}            # (80+120+50+100+100) / (100+100+50+100+150); the day without trading is skipped
    assert s["il_pc_oi"]["2026-12-01"] == 1.2 and "2026-12-03" not in s["il_pc_oi"]


def test_pc_candidate_days_follow_the_trading_week():
    days = [d.strftime("%a %d.%m") for d in ilpc.candidates("2025-12-25", dt.date(2026, 1, 12))]
    assert "Fri 26.12" not in days and "Sun 28.12" in days      # Sunday-Thursday until the switch
    assert "Sun 04.01" not in days and "Fri 09.01" in days      # Monday-Friday from January 2026


def test_rank_pct_is_point_in_time():
    s = pd.Series(range(100), index=pd.date_range("2010-01-01", periods=100, freq="MS"), dtype=float)
    r = ilmacro.rank_pct(s, win=120, minp=60)
    assert r.index[0] == s.index[59] and r.iloc[0] == 100 * 59 / 60 + 50 / 60   # the highest of its own past, nothing after it
    assert r.max() <= 100


def test_expo_ext_keeps_only_the_months_after_jkp(tmp_path):
    p = tmp_path / "il.json"
    p.write_text(json.dumps({"JKP": {"ext": {"months": ["2025-11", "2025-12", "2026-01", "2026-02"], "asof": "2026-02-10", "partial": True,
                                              "themes": {"value": [0.01, 0.02, 0.03, None], "momentum": [0.1, 0.2, None, None]},
                                              "mkt": [0.0, 0.0, 0.05, -0.01], "corr": {"value": [0.7, 36, 0.1, 0.02]}, "method": {"first": "2023-01"}}}}))
    e = jkp.expo_ext("2025-12", p)
    assert e["months"] == ["2026-01", "2026-02"] and e["themes"] == {"value": [0.03, None]}   # momentum has nothing after JKP
    assert e["mkt"] == [0.05, -0.01] and e["partial"] and e["overlap_from"] == "2023-01"
    assert jkp.expo_ext("2026-02", p) is None
