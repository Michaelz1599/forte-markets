"""tools/expo/build.py: the issuer-file parsers, ticker mapping, price statistics and factor percentiles."""
import importlib.util
import io
from pathlib import Path

import numpy as np
import pandas as pd

spec = importlib.util.spec_from_file_location("expo_build", Path(__file__).resolve().parents[1] / "tools" / "expo" / "build.py")
B = importlib.util.module_from_spec(spec)
spec.loader.exec_module(B)


def test_parse_ssga():
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    for r in [["Fund Name:", "SPDR S&P 500 ETF Trust"], ["Ticker Symbol:", "SPY"], ["Holdings:", "As of 18-Nov-2026"], [],
              ["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Sector", "Shares Held", "Local Currency"],
              ["APPLE INC", "AAPL", "037833100", "2046251", 7.5, "-", 1, "USD"],
              ["BERKSHIRE HATHAWAY INC CL B", "BRK.B", "084670702", "2073390", 1.5, "Financials", 1, "USD"],
              ["US DOLLAR", "CASH_USD", "-", "-", 0.1, "-", 1, "USD"]]:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    res = B.parse_ssga(buf.getvalue())
    assert res["asof"] == "2026-11-18"
    assert set(res["h"]) == {"AAPL", "BRK-B"}
    assert abs(sum(res["h"].values()) - 1) < 1e-6
    assert res["meta"]["AAPL"] == {"name": "APPLE INC", "s": None, "cu": "037833100"}   # SSGA leaves Sector as "-"
    assert res["meta"]["BRK-B"]["s"] == "F"


def test_canon_keys():
    m = B.canon_keys({"NVDA": 0.95, "BRKB": 0.05}, {"NVDA", "BRK-B"})
    assert set(m) == {"NVDA", "BRK-B"} and m["BRK-B"] == 0.05


def test_parse_invesco():
    csv = ("Fund Ticker,Security Identifier,Holding Ticker,Shares/Par Value,MarketValue,Weight,Name,Class of Shares,Sector,Date\n"
           "QQQ,037833100,AAPL ,1,1,8.8,Apple Inc,Common Stock,Information Technology,11/18/2026\n"
           "QQQ,02079K305,GOOGL,1,1,2.2,Alphabet Inc,Common Stock,Communication Services,11/18/2026\n")
    res = B.parse_invesco(csv)
    assert res["asof"] == "2026-11-18" and res["h"]["AAPL"] == 0.8


def test_parse_date():
    assert B.parse_date("As of 18-Nov-2026") == "2026-11-18"
    assert B.parse_date("Nov 18, 2026") == "2026-11-18"
    assert B.parse_date("11/18/2026") == "2026-11-18"


def test_price_stats():
    idx = pd.bdate_range("2024-11-01", "2026-11-18")
    rng = np.random.default_rng(1)
    b = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    x = 50 * (b / 100) ** 2          # twice the log moves of the bench: beta ~2 on weekly returns
    st = B.price_stats(pd.DataFrame({"SPY": b, "X": x}, index=idx))
    assert st["SPY"]["beta"] == 1.0
    assert 1.8 < st["X"]["beta"] < 2.3
    assert st["X"]["d"] == "2026-11-18" and st["X"]["r1"] is not None


def test_factor_scores():
    rows = {f"S{i}": {"s": "T", "roe": i, "roa": i, "nm": i, "de": 100 - i, "s3": i, "s1": i, "e3": i,
                      "ey": i / 1000, "dy": 0.0, "beta": 2 - i / 100, "r1": i} for i in range(100)}
    rows["BANK"] = {"s": "F", "roe": 99, "roa": 99, "nm": 99, "de": 1e9, "s3": None, "s1": None, "e3": None,
                    "ey": None, "dy": None, "beta": None, "r1": None}
    sc = B.factor_scores(rows, set(rows))
    assert sc["S99"]["fq"] > 0.95 and sc["S0"]["fq"] < 0.05
    assert sc["S99"]["flv"] > 0.95 and sc["S99"]["fm"] > 0.95
    assert sc["BANK"]["fq"] > 0.95          # debt/equity is ignored for financials
    assert sc["BANK"]["fg"] is None and sc["BANK"]["fm"] is None


def test_roll_weights():
    idx = pd.to_datetime(["2026-11-10", "2026-11-11", "2026-11-12"])
    close = pd.DataFrame({"A": [10, 10, 20], "B": [10, 10, 10]}, index=idx)
    h, to = B.roll_weights({"A": 0.4, "B": 0.4}, "2026-11-11", close)   # 0.2 of the ETF is a residual outside the list
    assert to == "2026-11-12"
    assert abs(sum(h.values()) - 0.8) < 1e-6 and abs(h["A"] / h["B"] - 2) < 1e-4


def test_gate():
    import datetime as dt
    gs = importlib.util.spec_from_file_location("expo_gate", Path(__file__).resolve().parents[1] / "tools" / "expo" / "gate.py")
    G = importlib.util.module_from_spec(gs)
    gs.loader.exec_module(G)
    utc = lambda s: dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)
    # Wed 25.11.2026 05:00 UTC (00:00 New York): the last finished session is Tue 24.11
    assert G.decide({"asof": "2026-11-24", "built": "2026-11-24T22:00Z"}, utc("2026-11-25T05:00"))[0] is True
    assert G.decide({"asof": "2026-11-23", "built": "2026-11-24T14:55Z"}, utc("2026-11-25T05:00"))[0] is False
    # Thu 26.11.2026 (Thanksgiving) after the close: built after it without data for it -> stop rebuilding
    assert G.decide({"asof": "2026-11-25", "built": "2026-11-26T22:30Z"}, utc("2026-11-26T23:30"))[0] is True
    assert G.decide({"asof": "2026-11-25", "built": "2026-11-26T05:00Z"}, utc("2026-11-26T23:30"))[0] is False
    # Sunday: the last session is Friday
    assert G.decide({"asof": "2026-11-27", "built": "2026-11-28T03:00Z"}, utc("2026-11-29T10:00"))[0] is True


def test_gate_il():
    import datetime as dt
    gs = importlib.util.spec_from_file_location("expo_gate2", Path(__file__).resolve().parents[1] / "tools" / "expo" / "gate.py")
    G = importlib.util.module_from_spec(gs)
    gs.loader.exec_module(G)
    utc = lambda s: dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)
    # Tue 1.12.2026 18:00 UTC = 20:00 Israel: today's TASE session is over
    assert G.decide({"asof": "2026-11-30", "built": "2026-11-30T16:00Z"}, utc("2026-12-01T18:00"), il=True)[0] is False
    assert G.decide({"asof": "2026-12-01", "built": "2026-12-01T16:30Z"}, utc("2026-12-01T18:00"), il=True)[0] is True
    # Tue 13:00 UTC: the session is still open, so Monday is the last one
    assert G.decide({"asof": "2026-11-30", "built": "2026-11-30T16:00Z"}, utc("2026-12-01T13:00"), il=True)[0] is True
    # Saturday: Friday's short session (until 14:30)
    assert G.decide({"asof": "2026-12-04", "built": "2026-12-04T13:00Z"}, utc("2026-12-05T10:00"), il=True)[0] is True


def test_norm_name():
    spec2 = importlib.util.spec_from_file_location("expo_build_il", Path(__file__).resolve().parents[1] / "tools" / "expo" / "build_il.py")
    BI = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(BI)
    assert BI.norm_name("מזרחי טפחות ע'ש") == BI.norm_name("מזרחי טפחות")
    assert BI.norm_name('בזק 1 ש"ח') == BI.norm_name("בזק")
    assert BI.norm_name('מליסרון מר 1 שח') == BI.norm_name("מליסרון")
    assert BI.norm_name('דמרי מ"ר 1 ש"ח') == BI.norm_name("דמרי")
    assert BI.norm_name("הבורסה לני\"ע") == BI.norm_name("הבורסה לניע")


def test_il_factors_synthetic():
    """Value planted in the returns shows up in the value theme; months, partial month and JKP correlation come out."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "expo"))
    import il_factors as F
    rng = np.random.default_rng(1)
    days = pd.bdate_range("2021-06-01", "2026-12-04")
    n = 160
    syms = [f"S{i}.TA" for i in range(n)]
    ep = rng.uniform(-0.05, 0.2, n)                       # earnings yield, fixed over time
    daily = rng.normal(0.0002, 0.015, (len(days), n)) + (ep - 0.07) * 0.004   # cheap shares earn more
    close = pd.DataFrame(100 * np.exp(np.cumsum(daily, axis=0)), index=days, columns=syms)
    close["^TA125.TA"] = 100 * np.exp(np.cumsum(daily.mean(axis=1)))
    div = pd.DataFrame(0.0, index=days, columns=syms)
    mcap = {s: float(rng.uniform(0.2e9, 40e9)) for s in syms}
    fund = {}
    for k, s in enumerate(syms):
        hist = []
        for y in range(2020, 2026):
            eq = mcap[s] * 0.5
            hist.append({"fy": f"{y}-12-31", "ni": ep[k] * mcap[s] * close[s].iloc[-1] / close[s].iloc[-1], "eq": eq,
                         "ta": eq * 3, "rev": eq, "debt": eq})
        fund[s] = {"fcur": "ILS", "hist": hist}
    jm = [str(p) for p in pd.period_range("2023-01", "2025-12", freq="M")]
    jkp = {"months": jm, "series": {"value": list(rng.normal(0, 0.02, len(jm)))}, "mkt": {"r": list(rng.normal(0, 0.03, len(jm)))}}
    out = F.build(close, div, "^TA125.TA", None, mcap, fund, jkp)
    assert out and out["months"][0] == "2023-01" and out["months"][-1] == "2026-12" and out["partial"]
    v = [x for x in out["themes"]["value"] if x is not None]
    assert len(v) > 40 and np.mean(v) > 0.003
    assert "value" in out["corr"] and out["corr"]["value"][1] == 36
    assert all(len(r) == len(out["months"]) for r in out["themes"].values())
