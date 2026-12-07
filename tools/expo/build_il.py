#!/usr/bin/env python3
"""Nightly market data for the Israeli side of the exposure dashboard (פורטה מניות ישראל מול ת"א-125).

Writes data/expo/il.json, which the dashboard reads when it is opened (beside market.json, the US side). Fund holdings
never come here (the repo is public): they are uploaded in the dashboard and stay in the user's browser.

  Index weights  TASE's own API (api.tase.co.il/api/index/components, the one market.tase.co.il uses): the members of
                 TA-125 and of every TASE index the Israeli fund holds through ETFs (IDX), with their index weights,
                 free float and market value. A failed index keeps its last good list, marked stale.
  Shares         config/tase_all.json (every TASE share: Yahoo symbol, TASE sector, security number, flags).
  Prices         Yahoo daily closes (2 years) of every TASE share, with the agorot/shekel unit jumps fixed: 12-month
                 return, beta vs TA-125 (2 years of weekly returns), dividend yield (each dividend over the close of
                 its ex-date, so the unit does not matter).
  Fundamentals   Yahoo (quote summary + annual income statement) on a rotation, oldest first (data/expo/fund_il.json):
                 ROE, ROA, net margin, debt/equity, sales growth 1y and 3y CAGR, EPS 3y CAGR; P/E and P/B from the
                 TASE market value over net income and equity (Yahoo's own P/E mixes agorot and shekels).
  Factors        the percentile of each metric against the TA-125 members that have it; a factor = the mean of its
                 metrics' percentiles (the US side's definitions, tools/expo/build.py FACTORS).
  Names          a lookup from the names Forte's systems use (data/marketing/holdings.json -> issuers.json), TASE names,
                 security numbers and ISINs to the keys used here, so a holdings list with names only resolves.
  JKP            the Israeli factor returns of Global Factor Data (data/derived/jkp_il.json, built by pipeline/jkp.py).

Usage: python tools/expo/build_il.py [--fund-budget SECONDS] [--fund-max N] [--offline]
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import math
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("expo_build", ROOT / "tools" / "expo" / "build.py")
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)
_spec2 = importlib.util.spec_from_file_location("il_factors", ROOT / "tools" / "expo" / "il_factors.py")
FX = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(FX)

OUT = ROOT / "data" / "expo" / "il.json"
FUND = ROOT / "data" / "expo" / "fund_il.json"
TASE_ALL = ROOT / "config" / "tase_all.json"
HOLD = ROOT / "data" / "marketing" / "holdings.json"
ISSUERS = ROOT / "data" / "marketing" / "issuers.json"
JKP = ROOT / "data" / "derived" / "jkp_il.json"
US_MARKET = ROOT / "data" / "expo" / "market.json"

API = "https://api.tase.co.il/api/index/components"
HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
       "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL", "Origin": "https://market.tase.co.il",
       "Referer": "https://market.tase.co.il/", "Content-Type": "application/json"}
# dashboard key: (TASE index number, name, what it holds). Numbers checked on 1.12.2026 against the member lists
# (149 = ת"א-נדל"ן per TheMarker; 181 = ת"א-בנייה, launched with 182/183 in 2020).
IDX = {"IL125": (137, 'ת"א-125', "125 המניות הגדולות בבורסה"), "IL35": (142, 'ת"א-35', "35 המניות הגדולות"),
       "IL90": (143, 'ת"א-90', 'ת"א-125 בלי ת"א-35'), "ILBANK": (164, 'ת"א-בנקים5', "חמשת הבנקים הגדולים"),
       "ILOG": (170, 'ת"א-נפט וגז', "שותפויות וחברות נפט וגז"), "ILRE": (149, 'ת"א-נדל"ן', 'נדל"ן ובינוי'),
       "ILCON": (181, 'ת"א-בנייה', "חברות בנייה")}
BENCH = "IL125"
BENCH_Y = "^TA125.TA"
# marketing issuer keys of indices -> the ETF keys of the dashboard (US ones decompose with the US side's data)
IDX_ISSUER = {"idx_ta125": "IL125", "idx_ta35": "IL35", "idx_ta90": "IL90", "idx_ta_banks": "ILBANK",
              "idx_ta_construction": "ILCON", "idx_ta_oilgas": "ILOG", "idx_ta_re": "ILRE", "idx_ndx": "QQQ",
              "idx_spx": "SPY", "idx_spx_ew": "RSP", "idx_sox": "SOXX", "idx_semi10": "SOXX", "idx_cyber": "CIBR",
              "idx_XLK": "XLK", "idx_XLV": "XLV", "idx_XLC": "XLC", "idx_XLF": "XLF", "idx_XLI": "XLI", "idx_XLP": "XLP",
              "idx_XLE": "XLE", "idx_XLU": "XLU", "idx_XLB": "XLB", "idx_XLY": "XLY", "idx_XLRE": "XLRE", "idx_XAR": "XAR",
              "idx_VGT": "VGT", "idx_VHT": "VHT", "idx_VXUS": "VXUS", "idx_GDX": "GDX", "idx_IYF": "IYF", "idx_FDIS": "FDIS",
              "idx_ISTB": "BOND"}
# TASE super-sectors (config/tase_all.json "l1") -> short codes for the dashboard
L1 = {"בנקים": "BK", "ביטוח": "IN", "שרותים פיננסיים": "FS", "ביומד": "BM", "טכנולוגיה": "TC", "מסחר ושרותים": "TR",
      'נדל"ן ובנייה': "RE", "תעשיה": "ID", "השקעה ואחזקות": "HD", "אנרגיה וחיפושי נפט וגז": "EN"}
FIN = {"BK", "IN", "FS"}           # debt/equity is not a quality measure for these
# TASE sub-sector -> theme of the Israeli view (a share can also carry the overlay il_dual)
THEMES = [["il_banks", "בנקים"], ["il_ins", "ביטוח"], ["il_finsvc", "שוק ההון ושירותים פיננסיים"],
          ["il_nbfi", "אשראי חוץ בנקאי"], ["il_re_il", 'נדל"ן מניב בישראל'], ["il_re_abroad", 'נדל"ן מניב בחו"ל'],
          ["il_constr", "בנייה ויזמות"], ["il_gas", "חיפושי נפט וגז"], ["il_fuel", "אנרגיה – זיקוק ודלקים"],
          ["il_renew", "אנרגיה מתחדשת וקלינטק"], ["il_def", "ביטחוניות"], ["il_semis", "מוליכים למחצה"],
          ["il_soft", "תוכנה ושירותי מידע"], ["il_elec", "אלקטרוניקה, תקשורת ורובוטיקה"], ["il_bio", "ביומד ופארמה"],
          ["il_retail", "קמעונאות וצריכה"], ["il_food", "מזון"], ["il_telco", "תקשורת ומדיה"],
          ["il_services", "שירותים, תיירות ותעופה"], ["il_hold", "השקעה ואחזקות"], ["il_ind", "תעשייה וחומרים"],
          ["il_foreign", 'מניות חו"ל'], ["il_dual", "חברות דואליות (נסחרות גם בחו\"ל)"]]
# investment themes of the Israeli view, on top of the sub-sector themes: [id, name, description, rule]. A rule takes TASE
# sub-sectors, symbols, dual listing, and (for the foreign shares in a portfolio) the US data's themes.
INV = [
    ["it_housing", "שוק הדיור בישראל", "יזמות וקבלנות מגורים וחומרי בניין",
     {"subs": ["בנייה"], "syms": ["ACKR.TA", "HAMAT.TA", "KLIL.TA", "SPEN.TA"]}],
    ["it_demo", "צמיחה דמוגרפית", "נהנות מגידול האוכלוסייה: בנייה למגורים, יצרני מזון, רשתות מזון ויבואני מזון, יצרני חשמל",
     {"subs": ["בנייה", "מזון"], "syms": ["SAE.TA", "RMLI.TA", "YHNF.TA", "VCTR.TA", "TTAM.TA", "MAXO.TA", "ECP.TA", "NTML.TA",
                                          "WILC.TA", "WLFD.TA", "DIPL.TA", "OPCE.TA", "MSKE.TA"]}],
    ["it_chips_ai", "שבבים ו-AI", 'מוליכים למחצה בת"א, ובתיק גם מניות חו"ל מתמות ה-AI',
     {"subs": ["מוליכים למחצה"], "us": ["ai_chips", "ai_cloud", "ai_power", "ai_soft", "ai_edge"]}],
    ["it_cyber", "סייבר", 'פאלו אלטו (סייברארק) ואלוט, ובתיק גם מניות סייבר בחו"ל', {"syms": ["PANW.TA", "ALLT.TA"], "us": ["cyber"]}],
    ["it_defense", "ביטחון ותעופה", "ביטחוניות וספקיות לתעשיית התעופה",
     {"subs": ["ביטחוניות"], "syms": ["BSEN.TA", "ASHO.TA", "TATT.TA"], "us": ["defense"]}],
    ["it_gas", "גז טבעי ונפט", "שותפויות הגז והנפט ובעלות המאגרים", {"subs": ["חיפושי נפט וגז"]}],
    ["it_green", "אנרגיה ירוקה", "ייצור חשמל מתחדש, אגירה וקלינטק", {"subs": ["אנרגיה מתחדשת", "קלינטק"]}],
    ["it_savings", "שוק ההון והחיסכון", "ביטוח ופנסיה, בתי השקעות והבורסה – נהנים מגידול החיסכון",
     {"subs": ["ביטוח"], "syms": ["TASE.TA", "MTAV.TA", "IBI.TA", "MRIN.TA", "MPP.TA", "ANLT.TA", "ALTF.TA", "MTRD.TA",
                                  "ATRY.TA", "PSHM.TA", "IBIU.TA"]}],
    ["it_consumer", "הצרכן הישראלי", "קמעונאות, מזון, אופנה, תקשורת ויבואני רכב",
     {"subs": ["רשתות שיווק", "מזון", "אופנה והלבשה", "תקשורת ומדיה"], "syms": ["DLEA.TA", "UNMI.TA", "CRSM.TA", "HLMS.TA"]}],
    ["it_tourism", "תיירות ותעופה", "מלונאות, תיירות וחברות תעופה", {"subs": ["מלונאות ותיירות"], "syms": ["ELAL.TA", "ISRG.TA"]}],
    ["it_dollar", "חשיפה לדולר (יצואניות, דואליות ומניות חו\"ל)",
     'רוב ההכנסות בחו"ל: דואליות, ביטחוניות, שבבים, פארמה ונדל"ן בחו"ל, וגם כל מניות חו"ל שבתיק – רגישות לשער השקל',
     {"subs": ["ביטחוניות", "מוליכים למחצה", "פארמה", 'נדל"ן מניב בחו"ל'], "syms": ["ICL.TA", "DELG.TA"], "dual": True, "foreign": True}],
]


def inv_tags(sym: str, sub: str, dual: bool) -> list[str]:
    out = []
    for tid, _, _, r in INV:
        if sub in r.get("subs", []) or sym in r.get("syms", []) or (dual and r.get("dual")):
            out.append(tid)
    return out


SUB = {"בנקים": "il_banks", "ביטוח": "il_ins", "שרותים פיננסיים": "il_finsvc", "אשראי חוץ בנקאי": "il_nbfi",
       'נדל"ן מניב בישראל': "il_re_il", 'נדל"ן מניב בחו"ל': "il_re_abroad", "בנייה": "il_constr",
       "חיפושי נפט וגז": "il_gas", "אנרגיה": "il_fuel", "אנרגיה מתחדשת": "il_renew", "קלינטק": "il_renew",
       "ביטחוניות": "il_def", "מוליכים למחצה": "il_semis", "תוכנה ואינטרנט": "il_soft", "שרותי מידע": "il_soft",
       "השקעות בהייטק": "il_soft", "קרנות הייטק": "il_soft", "פודטק": "il_food", "אלקטרוניקה ואופטיקה": "il_elec",
       "ציוד תקשורת": "il_elec", "רובוטיקה ותלת מימד": "il_elec", "ביוטכנולוגיה": "il_bio", "מכשור רפואי": "il_bio",
       "פארמה": "il_bio", "קנאביס": "il_bio", "השקעות במדעי החיים": "il_bio", "רשתות שיווק": "il_retail",
       "מסחר": "il_retail", "אופנה והלבשה": "il_retail", "מזון": "il_food", "תקשורת ומדיה": "il_telco",
       "שרותים": "il_services", "מלונאות ותיירות": "il_services", "השקעה ואחזקות": "il_hold",
       "חברות ללא פעילות ומעטפת": "il_hold", "מתכת ומוצרי בניה": "il_ind", "חשמל": "il_ind",
       "כימיה, גומי ופלסטיק": "il_ind", "עץ, נייר ודפוס": "il_ind"}
# JKP themes shown beside the dashboard's factors (dashboard factor -> JKP theme)
JKP_MAP = {"fq": "quality", "fg": "profit_growth", "fv": "value", "flv": "low_risk", "fm": "momentum", "size": "size"}
JKP_KEEP = ["value", "momentum", "quality", "profitability", "profit_growth", "low_risk", "size", "investment", "low_leverage"]

log = B.log
dmy = B.dmy
num = B.num


def norm_name(s: str) -> str:
    """The comparison form of a Hebrew security name: 'מזרחי טפחות ע'ש' == 'מזרחי טפחות', 'בזק 1 ש"ח' == 'בזק'.
    The dashboard has the same function (normName) and must stay in step with this one."""
    s = str(s or "").strip()
    s = re.sub(r"\d+(\.\d+)?\s*ש[\"'״׳]?ח", " ", s)                      # par value: 1 ש"ח, 0.01 שח
    s = re.sub(r"(^|\s)(מ[\"'״׳]?ר|מר|ע[\"'״׳]?ש|יה[\"'״׳]?ש|בע[\"'״׳]?מ|רגיל|סטוק|מניות רגילות|ד)(?=\s|$)", " ", s)
    s = re.sub(r"[\s\"'״׳`.\-–(),]", "", s)
    return re.sub(r"^\d+(?=\D)", "", s)                                   # series digit glued in front: 1שניב


def prefix_match(n: str, table: dict) -> str | None:
    """'דלק ייזום נכסים בע"מ' -> the TASE share 'דלק ייזום': the longest TASE name the given name starts with, or the
    one TASE name that starts with the given name ('תיגבור' -> 'תיגבור קבוצה'). None when it is not unique."""
    if len(n) < 3:
        return None
    a = [k for k in table if len(k) >= 3 and n.startswith(k)]
    if a:
        best = max(a, key=len)
        return table[best] if sum(1 for k in a if len(k) == len(best)) == 1 else None
    b = [k for k in table if k.startswith(n)]
    return table[b[0]] if len(b) == 1 else None


def tase_post(oid: int, page: int, s) -> dict:
    r = s.post(API, json={"oId": oid, "lang": "0", "pageNum": page, "TotalRec": 1}, headers=HDR, timeout=30)
    r.raise_for_status()
    return r.json()


def index_members(oid: int, s) -> tuple[list[dict], str | None]:
    items, trade = [], None
    for page in range(1, 40):
        j = tase_post(oid, page, s)
        it = j.get("Items") or []
        trade = trade or j.get("TradeDate")
        items += it
        if not it or len(items) >= (j.get("TotalRec") or 0):
            break
        time.sleep(0.3)
    d = re.match(r"(\d{2})/(\d{2})/(\d{4})", trade or "")
    return items, (f"{d.group(3)}-{d.group(2)}-{d.group(1)}" if d else None)


def fix_units(close: pd.DataFrame) -> list[str]:
    """Yahoo's TASE series jump x100 where the quote unit changes between agorot and shekels: rescale the earlier part
    to the latest unit (as pipeline/israel.py fix_units does for the market dashboard)."""
    fixed = []
    for sym in close.columns:
        s = close[sym].dropna()
        if len(s) < 2:
            continue
        r = (s / s.shift(1)).iloc[1:]
        jumps = r[(r > 30) | (r < 1 / 30)]
        if jumps.empty:
            continue
        f = pd.Series(1.0, index=close.index)
        for d, x in jumps.items():
            f[f.index < d] *= 10.0 ** round(math.log10(x))
        close[sym] = close[sym] * f
        fixed.append(sym)
    return fixed


def yahoo_bars(syms: list[str], days: int = 760) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(closes, dividends) for TASE symbols; today's bar is dropped while the TASE session is open."""
    import yfinance as yf
    start = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    cl, dv = [], []
    for i in range(0, len(syms), 120):
        chunk = syms[i:i + 120]
        for attempt in range(2):
            try:
                raw = yf.download(chunk, start=start, auto_adjust=False, actions=True, progress=False, threads=True,
                                  group_by="column", multi_level_index=True, timeout=30)
                c, d = raw["Close"], raw["Dividends"] if "Dividends" in raw else None
                if isinstance(c, pd.Series):
                    c = c.to_frame(chunk[0])
                cl.append(c)
                if d is not None:
                    dv.append(d.to_frame(chunk[0]) if isinstance(d, pd.Series) else d)
                break
            except Exception as e:
                log(f"  prices chunk {i}: {type(e).__name__} {str(e)[:120]}")
                time.sleep(5)
    if not cl:
        return pd.DataFrame(), pd.DataFrame()
    close = pd.concat(cl, axis=1)
    close = close.loc[:, ~close.columns.duplicated()]
    close.index = pd.to_datetime(close.index).tz_localize(None)
    close = close.sort_index().dropna(how="all")
    div = pd.concat(dv, axis=1) if dv else pd.DataFrame(index=close.index)
    div = div.loc[:, ~div.columns.duplicated()]
    div.index = pd.to_datetime(div.index).tz_localize(None)
    from zoneinfo import ZoneInfo
    il = dt.datetime.now(ZoneInfo("Asia/Jerusalem"))
    close_t = (14, 30) if il.weekday() == 4 else (17, 45)
    if len(close) and close.index[-1].date() >= il.date() and (il.hour, il.minute) < close_t:
        close = close.iloc[:-1]
    return close, div.reindex(close.index)


def div_yield(close: pd.Series, div: pd.Series | None, last: pd.Timestamp) -> float | None:
    """Trailing 12-month dividend yield, %: each dividend over the close of its ex-date (unit-safe)."""
    if div is None:
        return 0.0
    d = div[(div.index > last - pd.DateOffset(years=1)) & (div > 0)]
    y = 0.0
    for t, v in d.items():
        p = close.get(t)
        if p is None or p != p:
            p = close[:t].dropna().iloc[-1] if len(close[:t].dropna()) else None
        if p:
            y += v / p
    return round(y * 100, 2)


HIST_V = 2      # statement history version: records of an older version are fetched again first


def statements(tk) -> list[dict]:
    """Annual statements, newest first: fiscal year end, revenue, net income to common, equity, total assets, total debt
    (reporting currency). The factor returns after JKP's last month (il_factors.py) use them point in time."""
    inc, bal = tk.income_stmt, tk.balance_sheet
    cols = {}
    pick = lambda df, keys, col: next((num(df.at[k, col]) for k in keys if df is not None and k in df.index and col in df.columns
                                       and num(df.at[k, col]) is not None), None)
    for df in (inc, bal):
        if df is None or df.empty:
            continue
        for c in df.columns:
            cols.setdefault(pd.Timestamp(c).date().isoformat(), c)
    out = []
    for fy in sorted(cols, reverse=True)[:5]:
        c = pd.Timestamp(fy)
        ci = next((x for x in (inc.columns if inc is not None else []) if pd.Timestamp(x).date().isoformat() == fy), None)
        cb = next((x for x in (bal.columns if bal is not None else []) if pd.Timestamp(x).date().isoformat() == fy), None)
        h = {"fy": fy,
             "rev": pick(inc, ("Total Revenue", "Operating Revenue"), ci) if ci is not None else None,
             "ni": pick(inc, ("Net Income Common Stockholders", "Net Income", "Net Income Continuous Operations"), ci) if ci is not None else None,
             "gp": pick(inc, ("Gross Profit",), ci) if ci is not None else None,
             "oi": pick(inc, ("Operating Income", "Total Operating Income As Reported"), ci) if ci is not None else None,
             "eq": pick(bal, ("Common Stock Equity", "Stockholders Equity", "Total Equity Gross Minority Interest"), cb) if cb is not None else None,
             "ta": pick(bal, ("Total Assets",), cb) if cb is not None else None,
             "debt": pick(bal, ("Total Debt",), cb) if cb is not None else None}
        h = {k: (round(v) if isinstance(v, float) else v) for k, v in h.items() if v is not None}
        if len(h) > 1:
            out.append(h)
    return out


def fundamentals_il(sym: str) -> dict:
    """Yahoo quote summary + annual income statement of one TASE share. Ratios only, plus the amounts P/E and P/B
    need (net income, equity, in the reporting currency fcur)."""
    import yfinance as yf
    tk = yf.Ticker(sym)
    info = tk.info or {}
    if not info or info.get("quoteType") not in (None, "EQUITY"):
        raise ValueError(f"quoteType {info.get('quoteType')}")
    f = lambda k, m=1.0: (None if num(info.get(k)) is None else round(num(info.get(k)) * m, 4))
    so = num(info.get("sharesOutstanding")) or num(info.get("impliedSharesOutstanding"))
    bv = num(info.get("bookValue"))
    r = {"at": B.today_il(), "roe": f("returnOnEquity", 100), "roa": f("returnOnAssets", 100), "nm": f("profitMargins", 100),
         "de": f("debtToEquity", 0.01), "qs1": f("revenueGrowth", 100), "ni": num(info.get("netIncomeToCommon")),
         "eq": (bv * so) if (bv and so) else None, "so": so, "mcapY": num(info.get("marketCap")),
         "cur": info.get("currency"), "fcur": info.get("financialCurrency"), "name": info.get("shortName") or info.get("longName")}
    try:
        r["hist"], r["hv"] = statements(tk), HIST_V
    except Exception as e:
        r["histErr"] = type(e).__name__[:40]
    try:
        inc = tk.income_stmt
        if inc is not None and not inc.empty:
            inc = inc[sorted(inc.columns, key=pd.Timestamp, reverse=True)]
            rev = next((inc.loc[k] for k in ("Total Revenue", "Operating Revenue") if k in inc.index), None)
            eps = next((inc.loc[k] for k in ("Diluted EPS", "Basic EPS") if k in inc.index), None)
            rv = [num(x) for x in rev.tolist()] if rev is not None else []
            ev = [num(x) for x in eps.tolist()] if eps is not None else []
            r["fy"] = pd.Timestamp(inc.columns[0]).date().isoformat()
            if len(rv) >= 2:
                r["s1"] = B._cagr(rv[0], rv[1], 1)
            if len(rv) >= 4:
                r["s3"] = B._cagr(rv[0], rv[3], 3)
            elif len(rv) == 3:
                r["s3"] = B._cagr(rv[0], rv[2], 2)
            if len(ev) >= 4:
                r["e3"] = B._cagr(ev[0], ev[3], 3)
            elif len(ev) == 3:
                r["e3"] = B._cagr(ev[0], ev[2], 2)
    except Exception as e:
        r["incErr"] = type(e).__name__[:40]
    return {k: v for k, v in r.items() if v is not None}


def refresh(fund: dict, syms: list[str], budget_s: float, max_n: int) -> tuple[int, int, list[str]]:
    """syms largest first. Never fetched, failed, or without the statement history first (largest first), then the oldest."""
    rank = {s: i for i, s in enumerate(syms)}
    ok = lambda s: "at" in fund.get(s, {}) and "err" not in fund.get(s, {}) and fund.get(s, {}).get("hv") == HIST_V
    order = sorted(syms, key=lambda s: (ok(s), fund.get(s, {}).get("at", "") if ok(s) else "", rank[s]))
    todo, t0, done, failed, errs = order[:max_n], time.time(), 0, 0, []
    from concurrent.futures import ThreadPoolExecutor

    def one(s):
        if time.time() - t0 > budget_s:
            return s, None, "budget"
        try:
            return s, fundamentals_il(s), None
        except Exception as e:
            return s, None, f"{type(e).__name__}: {str(e)[:80]}"
    with ThreadPoolExecutor(max_workers=4) as ex:
        for s, data, err in ex.map(one, todo):
            if data:
                fund[s] = data
                done += 1
            elif err != "budget":
                failed += 1
                fund[s] = {**fund.get(s, {}), "at": fund.get(s, {}).get("at", B.today_il()), "err": err}
                if len(errs) < 6:
                    errs.append(f"{s}: {err}")
    return done, failed, errs


def first_y(y: str) -> list[str]:
    return [x for x in str(y or "").split("|") if x]


def jkp_block(ext: dict | None = None) -> dict | None:
    j = B.load_json(JKP, None)
    if not j:
        return None
    ki = {k: i for i, k in enumerate(j["keys"])}
    pick = lambda st: {p: [st[p][ki["ret"]], st[p][ki["vol"]], st[p][ki["sharpe"]], st[p][ki["cum"]], st[p][ki["n"]]]
                       for p in j["periods"] if p in st}
    months = j["months"]
    keep = 180
    th = []
    for t in j["themes"]:
        if t["id"] in JKP_KEEP:
            th.append({"id": t["id"], "name": t["name"], "desc": t.get("desc", ""), "n": t["n"], "st": pick(t["st"]),
                       "r": [None if x is None else round(x, 4) for x in j["series"][t["id"]][-keep:]]})
    return {"asof": j["asof"], "src": j["src"]["page"], "file": j["src"]["url"], "weighting": j["src"]["weighting"],
            "cols": ["ret", "vol", "sharpe", "cum", "n"], "periods": j["periods"], "map": JKP_MAP,
            "months": months[-keep:], "mkt": {"st": pick(j["mkt"]["st"]), "r": [round(x, 4) for x in j["mkt"]["r"][-keep:]]},
            "themes": th, "ext": ext}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fund-budget", type=float, default=900)
    ap.add_argument("--fund-max", type=int, default=160)
    ap.add_argument("--offline", action="store_true")
    a = ap.parse_args()
    import requests
    built = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    tall = json.loads(TASE_ALL.read_text(encoding="utf-8"))
    sectors = tall["sectors"]
    by_id = {int(s["id"]): s for s in tall["stocks"] if s.get("id")}
    prev = B.load_json(OUT, {})
    cache = B.load_json(FUND, {})
    fund = cache.get("items", {})
    sources = []

    # 1. index members and weights (TASE)
    idx, isin_of, mv = {}, {}, {}
    sess = requests.Session()
    for k, (oid, name, what) in IDX.items():
        e = {"n": name, "exp": what, "kind": "equity", "m": "actual", "oid": oid}
        try:
            if a.offline:
                raise RuntimeError("offline")
            items, trade = index_members(oid, sess)
            h, miss = {}, []
            for x in items:
                st = by_id.get(int(x["SecurityNumber"]))
                key = first_y(st["y"])[0] if st else f"TASE:{x['SecurityNumber']}"
                if not st:
                    miss.append(x["ShortName"].strip())
                h[key] = h.get(key, 0.0) + float(x.get("Weight") or 0) / 100
                isin_of[key] = x.get("ISIN")
                if x.get("MarketValue") is not None:
                    mv[key] = float(x["MarketValue"])       # ₪ millions
                if k == BENCH:
                    e.setdefault("ff", {})[key] = x.get("FreeFloatPercent")
            tot = sum(h.values())
            if not h or abs(tot - 1) > 0.02:
                raise ValueError(f"{len(h)} members, weights sum {tot:.3f}")
            e.update(h={kk: round(v / tot, 6) for kk, v in sorted(h.items(), key=lambda z: -z[1])}, asOf=trade, stale=0,
                     src=f"הבורסה לני\"ע – הרכב המדד ומשקלותיו (מדד {oid}, {len(h)} מניות, נכון ל-{dmy(trade)})")
            if miss:
                e["miss"] = miss
            log(f"index {k} ({oid}): {len(h)} members, sum {tot:.4f}, as of {trade}" + (f", not in tase_all: {miss}" if miss else ""))
        except Exception as ex:
            p = prev.get("IDX", {}).get(k)
            if p:
                e.update({kk: p[kk] for kk in ("h", "asOf", "src", "ff") if kk in p}, stale=1)
                for kk in p.get("h", {}):
                    if prev.get("SEC", {}).get(kk, {}).get("isin"):
                        isin_of[kk] = prev["SEC"][kk]["isin"]
            else:
                e.update(h={}, asOf=None, stale=1, src="אין נתונים")
            log(f"index {k} ({oid}): FAILED {type(ex).__name__}: {str(ex)[:140]}")
            if not a.offline:
                sources.append({"key": "idx_" + k, "name": f"הרכב {name}", "ok": False, "asOf": e.get("asOf"), "msg": f"{type(ex).__name__}: {str(ex)[:80]}"})
        e.pop("oid", None)
        idx[k] = e
    bench = idx[BENCH]["h"]
    if not bench:
        raise SystemExit("no TA-125 members")
    stale_idx = [k for k, e in idx.items() if e.get("stale")]
    sources.insert(0, {"key": "idx", "name": "הרכבי מדדי ת\"א ומשקלותיהם (הבורסה)", "ok": not stale_idx,
                       "asOf": idx[BENCH].get("asOf"), "msg": f"{len(IDX) - len(stale_idx)}/{len(IDX)} מדדים" + (f" · ישנים: {', '.join(stale_idx)}" if stale_idx else "")})

    # 2. universe: every TASE share that trades (not suspended), plus index members
    meta = {first_y(s["y"])[0]: s for s in tall["stocks"]}       # names and sectors, suspended shares included (index members)
    shares = {k: s for k, s in meta.items() if "s" not in s.get("f", "")}
    in_idx = {k for e in idx.values() for k in e["h"] if not k.startswith("TASE:")}
    universe = sorted(set(shares) | in_idx)
    log(f"universe: {len(universe)} TASE shares ({len(bench)} in TA-125)")

    # 3. prices (Yahoo), USD/ILS
    px, close, div, fixed, usd_s = {}, pd.DataFrame(), pd.DataFrame(), [], None
    usdils = None
    if not a.offline:
        try:
            close, div = yahoo_bars(universe + [BENCH_Y, "ILS=X"], days=1900)   # 5 years: factor returns need 2 before 2023
            if "ILS=X" in close:
                usd_s = close["ILS=X"].dropna()
                usdils = float(usd_s.iloc[-1])
                close = close.drop(columns=["ILS=X"])
            fixed = fix_units(close)
            st = B.price_stats(close, bench=BENCH_Y)
            for s, v in st.items():
                if s == BENCH_Y:
                    continue
                v["dy"] = div_yield(close[s], div[s] if s in div else None, close[s].dropna().index[-1])
                px[s] = v
            sources.append({"key": "prices", "name": "מחירים, תשואה 12 ח׳, בטא ודיבידנד (Yahoo)", "ok": len(px) >= 0.85 * len(universe),
                            "asOf": max((v["d"] for v in px.values()), default=None),
                            "msg": f"{len(px)}/{len(universe)} מניות" + (f" · תוקנו קפיצות יחידה ב-{len(fixed)}" if fixed else "")})
        except Exception as e:
            sources.append({"key": "prices", "name": "מחירים (Yahoo)", "ok": False, "asOf": None, "msg": f"{type(e).__name__}: {str(e)[:90]}"})
        log(f"prices: {len(px)}/{len(universe)}; unit jumps fixed in {len(fixed)}; USD/ILS {usdils}")
    if not px:
        px = cache.get("px", {})
    usdils = usdils or cache.get("usdils") or 3.7

    # 4. fundamentals rotation (Yahoo)
    if not a.offline:
        done, failed, errs = refresh(fund, sorted(universe, key=lambda s: -(mv.get(s) or 0)), a.fund_budget, a.fund_max)
        have = sum(1 for s in bench if fund.get(s, {}).get("at") and "err" not in fund.get(s, {}))
        sources.append({"key": "fund", "name": "נתונים פיננסיים לפקטורים (Yahoo)", "ok": have >= 0.8 * len(bench), "asOf": B.today_il(),
                        "msg": f"עודכנו {done}, נכשלו {failed} · יש נתונים ל-{have}/{len(bench)} ממניות ת\"א-125" + (f" · {'; '.join(errs[:2])}" if errs else "")})
        log(f"fundamentals: {done} refreshed, {failed} failed; TA-125 with data {have}/{len(bench)}; {errs[:4]}")
    fx = {"ILS": 1.0, "USD": usdils}

    # 5. per-stock records
    sec, rows = {}, {}
    l1_of = lambda sub: L1.get(sectors.get(sub, {}).get("l1", ""), "X")
    us_sec = B.load_json(US_MARKET, {}).get("SEC", {})
    us_cusip = {x["cu"]: t for t, x in us_sec.items() if x.get("cu")}

    def us_twin(s, sh):
        # the US listing of a dual-listed share: by CUSIP inside the ISIN (TASE keeps 'CYBR' as Palo Alto's symbol), then by symbol
        isin = isin_of.get(s) or ""
        t = us_cusip.get(isin[2:11]) if isin.startswith("US") else None
        return us_sec.get(t) if t else us_sec.get(sh.get("sym") or "") or us_sec.get(s.replace(".TA", ""))
    for s in universe:
        sh, f0, p0 = meta.get(s, {}), fund.get(s, {}), px.get(s, {})
        twin = us_twin(s, sh) if (not p0 and "roe" not in f0) else None
        sub = sh.get("sec") or ""
        code = l1_of(sub)
        th = [SUB[sub]] if sub in SUB else []
        if "d" in sh.get("f", ""):
            th.append("il_dual")
        th += inv_tags(s, sub, "d" in sh.get("f", ""))
        rec = {"n": sh.get("name") or f0.get("name") or s, "sym": sh.get("sym") or s.replace(".TA", ""), "s": code, "sub": sub,
               "c": "ישראל", "th": th, "il": 1, "w": round(bench.get(s, 0.0), 6), "sp": int(s in bench)}
        if sh.get("id"):
            rec["id"] = str(sh["id"])
        if isin_of.get(s):
            rec["isin"] = isin_of[s]
        # market value: TASE's (index members) else shares x last close (Yahoo quotes in agorot: ILA)
        mcap_ils = mv.get(s) * 1e6 if mv.get(s) and not twin else None
        if mcap_ils is None and f0.get("so") and p0.get("px"):
            mcap_ils = f0["so"] * p0["px"] / (100 if (f0.get("cur") or "ILA") == "ILA" else 1)
        if mcap_ils:
            rec["mc"] = round(mcap_ils / 1e9 / usdils, 3)      # $B, as on the US side
            rec["mcil"] = round(mcap_ils / 1e9, 2)             # ₪B
        fcx = fx.get(f0.get("fcur") or "ILS")
        fd = {}
        if f0.get("at") and "err" not in f0:
            if mcap_ils and f0.get("ni") and fcx and f0["ni"] > 0:
                rec["pe"] = round(mcap_ils / (f0["ni"] * fcx), 1)
            if mcap_ils and f0.get("eq") and fcx and f0["eq"] > 0:
                fd["pb"] = round(mcap_ils / (f0["eq"] * fcx), 2)
            fd.update({k: f0.get(k) for k in ("roe", "roa", "nm", "de", "s1", "s3", "e3")})
            if fd.get("s1") is None and f0.get("qs1") is not None:
                fd["s1"] = f0["qs1"]
            rec["fa"] = f0["at"]
        if p0:
            fd.update(beta=p0.get("beta"), r1=p0.get("r1"))
            rec["dy"] = p0.get("dy")
            rec["pd"] = p0.get("d")
        fd = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in fd.items() if v is not None}
        if fd:
            rec["fd"] = fd
        if twin and (twin.get("mc") or twin.get("fd")):
            # a dual-listed company that Yahoo does not quote in Tel Aviv (Palo Alto since its TASE listing): the data
            # of its US listing (same company; returns in dollars, beta vs SPY)
            rec.update({k: twin[k] for k in ("mc", "pe", "dy") if twin.get(k) is not None})
            if twin.get("mc"):
                rec["mcil"] = round(twin["mc"] * usdils, 2)
            fd = {**{k: v for k, v in (twin.get("fd") or {}).items() if k != "beta"}, **fd}
            fd.pop("beta", None)
            rec["fd"] = fd
            rec["c"] = twin.get("c") or rec["c"]
            rec["fa"] = twin.get("fa") or rec.get("fa")
            rec["twin"] = next((t for t, x in us_sec.items() if x is twin), sh.get("sym"))
        if not rec.get("mc"):
            rec["nd"] = 1
        rec["src"] = (f"נתוני החברה מהמסחר שלה בארה\"ב ({rec['twin']}) · " if rec.get("twin") else "") + ("הבורסה (משקל במדד) · " if s in mv else "") + \
            (f"Yahoo Finance: נתונים פיננסיים {dmy(f0['at'])}" if rec.get("fa") else "Yahoo Finance: אין נתונים פיננסיים") + \
            (f", מחיר {dmy(p0.get('d'))}" if p0 else "")
        sec[s] = rec
        pe = rec.get("pe")
        ey = (1 / pe) if pe else (-0.05 if rec.get("fa") and f0.get("ni") is not None and f0["ni"] < 0 else None)
        rows[s] = {"s": "F" if code in FIN else code, "roe": fd.get("roe"), "roa": fd.get("roa"), "nm": fd.get("nm"),
                   "de": fd.get("de"), "s3": fd.get("s3"), "s1": fd.get("s1"), "e3": fd.get("e3"), "ey": ey,
                   "dy": rec.get("dy"), "beta": fd.get("beta"), "r1": fd.get("r1")}
    for s, sc in B.factor_scores(rows, set(bench)).items():
        sec[s].update(sc)
    for s in sec:                       # size: percentile of market value among the TA-125 members
        pass
    # factor returns after JKP's last month (il_factors.py), from the same prices and the statement history
    ext = None
    if not close.empty:
        try:
            t0 = time.time()
            mc_now = {k: v["mcil"] * 1e9 for k, v in sec.items() if v.get("mcil")}
            fin = {k for k, v in sec.items() if v.get("s") in FIN}
            jk = B.load_json(JKP, None)
            if os.environ.get("EXPO_CALIB") == "1" and jk:
                FX.calibrate(close, div, BENCH_Y, usd_s, mc_now, fund, jk, fin, log)
            ext = FX.build(close, div, BENCH_Y, usd_s, mc_now, fund, jk, fin)
            if ext:
                ext.pop("_char", None)
            nh = sum(1 for k in bench if fund.get(k, {}).get("hist"))
            log(f"factor returns: {ext and len(ext['months'])} months to {ext and ext['asof']}, corr {ext and ext['corr']}; "
                f"TA-125 with statements {nh}/{len(bench)}; {time.time() - t0:.0f}s")
            if ext:
                ext["nhist"] = [nh, len(bench)]
        except Exception as e:
            log(f"factor returns failed: {type(e).__name__}: {e}")
    elif prev.get("JKP", {}).get("ext"):
        ext = prev["JKP"]["ext"]
    mcs = sorted(sec[s]["mc"] for s in bench if sec.get(s, {}).get("mc"))
    rk = B.pct_ranker(mcs)
    for s, v in sec.items():
        if v.get("mc"):
            v["fsz"] = round(float(rk(v["mc"])), 3)

    # 6. names -> keys (for holdings lists that have names only)
    names, nnames, ids = {}, {}, {}
    for s, v in sec.items():
        nnames.setdefault(norm_name(v["n"]), s)
        ids[v["sym"]] = s
        if v.get("id"):
            ids[v["id"]] = s
        if v.get("isin"):
            ids[v["isin"]] = s
    issuers = B.load_json(ISSUERS, {}).get("issuers", {})
    unk = []
    for hld in B.load_json(HOLD, {}).get("holdings", []):
        n, i = hld.get("n"), hld.get("i")
        key = None
        if i in IDX_ISSUER:
            key = IDX_ISSUER[i]
        elif i in issuers and issuers[i].get("y"):
            y = issuers[i]["y"]
            key = y if (y in sec or y in us_sec or not y.endswith(".TA")) else None
        if key is None and hld.get("k") == "stock":
            key = nnames.get(norm_name(n)) or prefix_match(norm_name(n), nnames)
        if key:
            names[n] = key
        elif hld.get("k") in ("stock", "etf"):
            unk.append(n)
    # foreign shares the funds hold that the US side has no data on (Rockhopper, RKH.L): a minimal record, so they
    # count as foreign holdings instead of unresolved
    xsec = {}
    for n, k in names.items():
        if k in sec or k in IDX or k in us_sec or k == "BOND" or k.endswith(".TA") or k in IDX_ISSUER.values():
            continue
        iss = next((issuers[h["i"]] for h in B.load_json(HOLD, {}).get("holdings", []) if h.get("n") == n and h.get("i") in issuers), {})
        xsec[k] = {"n": iss.get("en") or iss.get("he") or n, "s": "FOR", "c": 'חו"ל', "th": ["il_foreign"], "nd": 1,
                   "src": "מניה זרה שאין עליה נתונים בדשבורד"}
    log(f"names: {len(names)} from Forte's holdings lists, {len(nnames)} TASE names; unresolved stock/ETF names {len(unk)}: {unk[:12]}")

    # 7. coverage, write
    def cov(k):
        return round(100 * sum(w for t, w in bench.items() if sec.get(t, {}).get(k) is not None), 1)
    fcov = {k: cov(k) for k in B.FACTORS}
    ss = {}
    for t, w in bench.items():
        c = sec.get(t, {}).get("s", "X")
        ss[c] = round(ss.get(c, 0) + w, 4)
    dates = sorted(v["d"] for v in px.values()) if px else []
    asof = dates[len(dates) // 2] if dates else prev.get("asof")
    ok = all(x["ok"] for x in sources)
    out = {"_comment": "Built by tools/expo/build_il.py (see its docstring). Public market data only, no fund holdings.",
           "v": 1, "asof": asof, "built": built, "ok": ok, "sources": sources, "usdils": round(usdils, 4), "fcov": fcov,
           "nfund": sum(1 for v in sec.values() if v.get("fa")), "bench": BENCH, "SS_SECT": ss,
           "SECT": {v: k for k, v in L1.items()}, "THEMES": THEMES, "INV": [[t, n, d, r.get("us", []), int(bool(r.get("foreign")))] for t, n, d, r in INV], "JKP": jkp_block(ext), "IDX": idx,
           "NAMES": dict(sorted(names.items())), "NNAMES": nnames, "IDS": ids, "XSEC": xsec, "SEC": sec}
    B.write(OUT, out)
    B.write(FUND, {"_comment": "Cache of tools/expo/build_il.py: Yahoo fundamentals per TASE share (items), last prices (px).",
                   "items": dict(sorted(fund.items())), "px": px, "usdils": usdils})
    log(json.dumps({"asof": asof, "ok": ok, "fcov": fcov, "sources": [(x["key"], x["ok"], x["asOf"], x["msg"]) for x in sources]}, ensure_ascii=False))
    for t in ["LUMI.TA", "POLI.TA", "PHOE.TA", "ESLT.TA", "TEVA.TA", "NVMI.TA", "BIG.TA", "NWMD.TA", "AZRG.TA", "ICL.TA"]:
        v = sec.get(t, {})
        log(f"  {t} {v.get('n')}: w {v.get('w')} mc$B {v.get('mc')} pe {v.get('pe')} dy {v.get('dy')} pb {v.get('fd', {}).get('pb')} "
            + " ".join(f"{k}={v.get(k)}" for k in list(B.FACTORS) + ["fsz"]) + f" | {v.get('fd')}")


if __name__ == "__main__":
    main()
