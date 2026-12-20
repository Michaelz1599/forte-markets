"""Daily run: fetch every source, update the stored series, compute, build the static site.

python -m pipeline.run            # full run (what GitHub Actions does)
python -m pipeline.run --offline  # rebuild the site from stored data only (no network)
python -m pipeline.run --live     # during the US session: only today's live values (liveus), then rebuild
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
import traceback
from zoneinfo import ZoneInfo

from . import analogs, compute, drivers, breadth, earnings, housing, ilcharts, ilmacro, ilpc, israel, jkp, liveus, macro, markets, marketing, maya, ram, rexp, rs, sources, stats, uscal, usflows, valuation
from .common import (ROOT, SITE_DIR, STATE_DIR, Status, cutoff_date, dump_json, il_live_date, merge_series, read_series, today_utc,
                     write_series)

CONFIG = ROOT / "config" / "indicators.json"


def _last(d: dict) -> str | None:
    return max(d) if d else None


def step(status: Status, key: str, name: str, fn):
    try:
        return fn()
    except Exception as e:
        status.add(key, name, False, msg=f"{type(e).__name__}: {e}"[:300])
        traceback.print_exc()
        return None


def run(offline: bool = False, live: bool = False) -> int:
    st = Status()
    if live:   # keep the status of the last full run; only the live entry is replaced
        try:
            prev = json.loads((STATE_DIR / "status.json").read_text(encoding="utf-8"))
            st.sources = [x for x in prev.get("sources", []) if x.get("key") != "live_us"]
        except Exception:
            pass
    u = markets.load_universe()
    px = markets.with_baskets(markets.read_prices(), u)

    if not offline and not live:
        # 1. Prices for indices, factors, sectors and volatility (Yahoo Finance)
        res = step(st, "prices", "מחירי מדדים ופקטורים (Yahoo Finance)", lambda: markets.update_prices(u))
        if res:
            px, rep = res
            miss = rep["missing"]
            st.add("prices", "מחירי מדדים ופקטורים (Yahoo Finance)", len(miss) <= 3,
                   (px["^GSPC"].dropna().index.max() if "^GSPC" in px.columns else px.dropna(how="all").index.max()), f"{len(px.columns)} סימולים" + (f" · חסרים: {', '.join(miss[:8])}" if miss else "")
                   + (f" · חסרים בסלי הטכנולוגיה: {', '.join(rep['missingMembers'][:8])}" if rep.get("missingMembers") else ""))
            step(st, "ath", "שיאי כל הזמנים למרחק מהשיא", lambda: markets.update_ath(u, px))
            spx = step(st, "spx", "S&P 500 מ-1990", lambda: markets.spx_long(read_series("spx")))
            if spx:
                merge_series("spx", spx)
        # 2. Ratios and series derived from those prices
        if not px.empty:
            for sid, (a, b) in {"rsp_spy": ("RSP", "SPY"), "sphb_splv": ("SPHB", "SPLV"),
                                "xly_xlp": ("XLY", "XLP"), "cu_au": ("HG=F", "GC=F")}.items():
                r = markets.ratio_series(px, a, b)
                if r:
                    merge_series(sid, r)
            mv = markets.column(px, "^MOVE", 2)
            if mv:
                merge_series("move", mv)
        # 2b. Chaikin Money Flow of the S&P 500 (SPY)
        res = step(st, "cmf", "Chaikin Money Flow · SPY", lambda: markets.spy_cmf(read_series("cmf_spy")))
        if res:
            merge_series("cmf_spy", res)
            st.add("cmf", "Chaikin Money Flow · SPY", True, _last(res), f"{len(res)} ימים")
        # 3. CNN Fear & Greed and its components
        res = step(st, "cnn", "CNN Fear & Greed (6 סדרות)", sources.cnn)
        if res:
            data, via = res
            for sid, pts in data.items():
                merge_series(sid, pts)
            st.add("cnn", "CNN Fear & Greed (6 סדרות)", True, _last(data["fg"]), f"דרך {via}")
        # 4. Cboe: VIX, VIX3M, VVIX, SKEW (Yahoo as fallback)
        cb = {}
        for sym in ("VIX", "VIX3M", "VVIX", "SKEW"):
            try:
                cb[sym] = sources.cboe_history(sym)
            except Exception as e:
                ysym = "^" + sym
                cb[sym] = markets.column(px, ysym, 2)
                cb[sym + "_err"] = str(e)[:120]
        if cb.get("VIX"):
            merge_series("vix", cb["VIX"])
        if cb.get("VVIX"):
            merge_series("vvix", cb["VVIX"])
        if cb.get("SKEW"):
            merge_series("skew", cb["SKEW"])
        if cb.get("VIX") and cb.get("VIX3M"):
            merge_series("vix_ts", {d: round(v / cb["VIX3M"][d], 4) for d, v in cb["VIX"].items()
                                    if d in cb["VIX3M"] and cb["VIX3M"][d] > 0})
        errs = [k[:-4] for k in cb if k.endswith("_err")]
        st.add("cboe", "Cboe VIX, VIX3M, VVIX, SKEW", bool(cb.get("VIX")), _last(cb.get("VIX", {})),
               ("Yahoo כגיבוי עבור " + ", ".join(errs)) if errs else "")
        # 5. VIX futures: % spread from the highest monthly contract to spot VIX (McClellan)
        res = step(st, "vx", "Cboe חוזי VIX (מרווח מהחוזה הגבוה)", vix_futures_spread)
        if res:
            st.add("vx", "Cboe חוזי VIX (מרווח מהחוזה הגבוה)", True, res[0], res[1])
        # 6. AAII
        res = step(st, "aaii", "AAII", sources.aaii)
        if res:
            rep = merge_series("aaii_spread", res["aaii_spread"])
            merge_series("aaii_bull", res["aaii_bull"]); merge_series("aaii_bear", res["aaii_bear"])
            st.add("aaii", "AAII", True, _last(res["aaii_spread"]), "שבוע חדש נוסף" if rep["added"] else "אין פרסום חדש")
        # 6b. CFTC COT: speculators' net position in the S&P 500, Nasdaq, Dow and Russell futures
        res = step(st, "cot", "CFTC COT · פוזיציות ספקולנטים", cot_update)
        if res:
            st.add("cot", "CFTC COT · פוזיציות ספקולנטים", res[0] is not None and not res[2], res[0], res[1])
        # 7. FRED
        res = step(st, "fred", "FRED: פער HY, עקום, NFCI", sources.fred)
        if res:
            for sid, pts in res.items():
                merge_series(sid, pts)
            st.add("fred", "FRED: פער HY, עקום, NFCI", True, _last(res["hy_oas"]), "")
        # 7b. Macro: inflation, rates, spreads by rating, labour, money, fuel and power
        res = step(st, "macro", "מאקרו: FRED, הלמ\"ס, בנק ישראל, EIA", macro.run)
        if res:
            data, cv, msg = res
            for sid, pts in data.items():
                merge_series(sid, pts)
            if cv:
                dump_json(ROOT / "data" / "derived" / "curve.json", cv)
            st.add("macro", "מאקרו: FRED, הלמ\"ס, בנק ישראל, EIA", len(data) >= 40, _last(data.get("ust10y", {})), msg)
        # 7b1. Market value of stocks / GDP (Buffett indicator), US and Israel. Each run recomputes the whole series and
        # replaces the file: the current month's point moves with the market and history follows GDP revisions.
        res = step(st, "valuation", "מאקרו: אינדיקטור באפט (שווי שוק / תמ\"ג)", lambda: valuation.run(px))
        if res:
            data, msg, probs = res
            for sid, pts in data.items():
                write_series(sid, pts)
            st.add("valuation", "מאקרו: אינדיקטור באפט (שווי שוק / תמ\"ג)", len(data) == 2,
                   _last(data.get("buffett_us", {})), msg + (f" · {'; '.join(probs[:3])}" if probs else ""))
        # 7b1b. AI compute pricing: GPU rental prices (Ornn OCPI), their momentum and signals, Polymarket's forward prices
        res = step(st, "compute", "מאקרו: תמחור מחשוב AI (Ornn, Polymarket)", compute.run)
        if res:
            out, msg = res
            st.add("compute", "מאקרו: תמחור מחשוב AI (Ornn, Polymarket)", "חסרים" not in msg, compute.last_date(out), msg)
        # 7b1c. Rate expectations: the path the market prices for the Fed (fed funds futures) and the Bank of Israel (makam)
        res = step(st, "rexp", "מאקרו: ציפיות הריבית (חוזי ריבית הפד, מק\"מ)", rexp.run)
        if res:
            out, msg = res
            st.add("rexp", "מאקרו: ציפיות הריבית (חוזי ריבית הפד, מק\"מ)", "חסרים" not in msg, rexp.last_date(out), msg)
        # 7b1d. RAM prices: DRAM chips and modules (DRAMeXchange spot and contract), retail $/GB (RamRadar)
        res = step(st, "ram", "מאקרו: מחירי זיכרון RAM (DRAMeXchange, RamRadar)", ram.run)
        if res:
            out, msg = res
            st.add("ram", "מאקרו: מחירי זיכרון RAM (DRAMeXchange, RamRadar)", "חסרים" not in msg, ram.last_date(out), msg)
        # 7b2. What drives inflation (CPI components' contributions), US and Israel
        def _drivers():
            res, msg = {}, []
            for k, fn in (("us", lambda: drivers.us(macro.fred_series)), ("il", lambda: drivers.il(macro.cbs_cpi))):
                try:
                    res[k] = fn(); msg.append(f"{k.upper()} עד {res[k]['d'][-1][:7]}")
                except Exception as e:
                    msg.append(f"{k.upper()}: {type(e).__name__} {str(e)[:80]}")
            if not res:
                raise ValueError("; ".join(msg))
            old = json.loads(drivers.OUT.read_text(encoding="utf-8")) if drivers.OUT.exists() else {}
            dump_json(drivers.OUT, {**old, **res})
            return msg
        res = step(st, "drivers", "מאקרו: מרכיבי האינפלציה", _drivers)
        if res:
            st.add("drivers", "מאקרו: מרכיבי האינפלציה", not any(":" in m for m in res), None, " · ".join(res))
        # 7c. Macro analogs: past months that looked like today, and what stocks and industries did next
        res = step(st, "analogs", "מאקרו: תקופות דומות בעבר", lambda: analogs.run(macro.fred_series))
        if res:
            dump_json(analogs.OUT, res)
            st.add("analogs", "מאקרו: תקופות דומות בעבר", True, res["now"], f"{len(res['analogs'])} תקופות דומות מאז {res['from']}"
                   + ("" if res["ff"] else " · בלי נתוני תעשיות (Ken French לא זמין)"))
        # 8. Cboe daily put/call (best effort)
        res = step(st, "cboe_pc", "Cboe Put/Call יומי", sources.cboe_putcall)
        if res is not None:
            n = 0
            for sid, pts in res.items():
                if pts:
                    n += merge_series(sid, pts)["added"]
            st.add("cboe_pc", "Cboe Put/Call יומי", True, _last(res.get("pcc", {})) or _last(read_series("pcc")),
                   f"{n} ימים חדשים" if n else "אין יום חדש")
        # 9. S&P 500 member breadth
        res = step(st, "breadth", "רוחב שוק ומומנטום מרכיבי S&P 500", breadth.run)
        bextra = None
        if res:
            data, msg, mom, bextra = res
            for sid, pts in data.items():
                merge_series(sid, pts)
            if mom:
                dump_json(ROOT / "data" / "derived" / "sp_momentum.json", mom)
            summation_from_oscillator()
            st.add("breadth", "רוחב שוק ומומנטום מרכיבי S&P 500", True, _last(data.get("sp_pct200", {})), msg)
        # 9b. Where money flows in the US, the actual layer: creations and redemptions of SPY, the sector SPDRs and
        # other State Street ETFs (the estimate layer is computed in the breadth step above)
        res = step(st, "usflows", "לאן הכסף זורם בארה\"ב: קרנות הסל של State Street", usflows.run)
        if res:
            st.add("usflows", "לאן הכסף זורם בארה\"ב: קרנות הסל של State Street", len(res[0].get("missing") or []) <= 1, res[0]["asof"], res[1])
        # 10. RS for every US stock and for every factor, sector and theme ETF
        def _rs():
            members = bextra["members"] if bextra else None
            if members is None:
                try:
                    members = breadth.members()[2]
                except Exception:
                    members = None
            try:
                bars = markets.etf_ohlc(u)
            except Exception:
                bars = None
            if bars:
                dump_json(ROOT / "data" / "derived" / "cmf.json", markets.cmf_payload(bars))
                fac = [it["sym"] for g in u["groups"] if g["kind"] == "factor" for it in g["items"]] + [u["benchmark"]]
                fac = [c for c in dict.fromkeys(fac) if c in bars["close"].columns]
                ohlc = {k: v[fac] for k, v in bars.items() if k in ("close", "high", "low")}
            else:
                ohlc = None
            return rs.run(px, u, members, bextra["bars"] if bextra else None, ohlc)
        # 10a. Economic calendar: implied moves for the coming reports, reactions and EPS for the reported ones
        if (earnings.CAL / "manifest.json").exists():
            res = step(st, "uscal", "יומן כלכלי: כל דוחות ארה\"ב מעל 10 מיליארד דולר (Nasdaq)", uscal.run)
            if res:
                st.add("uscal", "יומן כלכלי: כל דוחות ארה\"ב מעל 10 מיליארד דולר (Nasdaq)", True, res[0]["asof"][:10], res[1])
            res = step(st, "earnings", "יומן כלכלי: תנועה מגולמת ותוצאות דוחות", lambda: earnings.run(px))
            if res:
                st.add("earnings", "יומן כלכלי: תנועה מגולמת ותוצאות דוחות", True, res[0]["asof"][:10], res[1])
            res = step(st, "maya", "יומן כלכלי: דוחות ושיחות ועידה בישראל (מאיה)", maya.run)
            if res:
                st.add("maya", "יומן כלכלי: דוחות ושיחות ועידה בישראל (מאיה)", True, res[0]["asof"][:10], res[1])
        # 10b. Israel: breadth, sentiment proxies, sectors, RS of the large TASE names, Israeli macro
        res = step(st, "israel", "ישראל: רוחב, סנטימנט, סקטורים ומאקרו", lambda: israel.run(px))
        if res:
            data, payload, msg = res
            for sid, pts in data.items():
                if pts:
                    merge_series(sid, pts)
            dump_json(israel.DERIVED, payload)
            il_live = il_live_date()
            if il_live and il_live > cutoff_date() and payload.get("asof") == il_live:
                msg += " · ת\"א ושער הדולר: נכון ל-" + dt.datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%H:%M")
            st.add("israel", "ישראל: רוחב, סנטימנט, סקטורים ומאקרו", payload["n"] >= 50, payload["asof"], msg)
        # 10b0. "גרפים - ישראל" (analysis tab): daily bars of every share on the TASE, for the TradingView-style charts
        res = step(st, "ilcharts", "גרפים - ישראל: נרות ו-ווליום לכל המניות בבורסה", ilcharts.run)
        if res:
            state, msg = res
            st.add("ilcharts", "גרפים - ישראל: נרות ו-ווליום לכל המניות בבורסה", state["n"] >= 0.7 * state["of"], state["asof"], msg)
        # 10b0a. Statistics tab, Israel: the annualized volatility of every TASE share, from the bars above. The US side
        # runs in its own workflow (.github/workflows/stats.yml, pipeline/stats.py --us) once per US session; its state
        # is reported here so a stalled US update shows in the admin tab
        res = step(st, "stats_il", "סטטיסטיקה: סטיית תקן לכל המניות בבורסה", stats.run_il)
        if res:
            st.add("stats_il", "סטטיסטיקה: סטיית תקן לכל המניות בבורסה", True, res[0]["asof"], res[1])
        res = step(st, "stats_us", "סטטיסטיקה: סטיית תקן לכל המניות בארה\"ב (עבודה נפרדת)", stats.us_status)
        if res:
            st.add("stats_us", "סטטיסטיקה: סטיית תקן לכל המניות בארה\"ב (עבודה נפרדת)", res[0], res[1], res[2])
        # 10b1. Israeli factors (Momentum tab, Israel): JKP's monthly factor and theme returns, downloaded again only when
        # JKP publish a new release (about once a year); a failure keeps the stored file
        res = step(st, "jkp", "ישראל: פקטורים (JKP Global Factor Data)", jkp.run)
        if res:
            st.add("jkp", "ישראל: פקטורים (JKP Global Factor Data)", True, res[0]["asof"], res[1])
        # 10b2. Put/Call of the TA-35 options (Sentiment tab, Israel): the days not yet fetched from TASE, newest first,
        # within a time budget (the history fills back to 2018 over a few runs); then the 5-day and open-interest ratios
        res = step(st, "ilpc", "ישראל: Put/Call של אופציות ת\"א 35 (הבורסה)", lambda: ilpc.update(budget_s=150))
        if res:
            rows, msg = res
            for sid, pts in ilpc.series(rows).items():
                if pts:
                    merge_series(sid, pts)
            last = max((d for d, r in rows.items() if r.get("n")), default=None)
            st.add("ilpc", "ישראל: Put/Call של אופציות ת\"א 35 (הבורסה)", last is not None, last, msg)
        # 10b3. Forte's Israeli version of the VP section (Macro tab, Israel): the 10-year bond against a fair value and
        # a macro risk index, from the Israeli series stored above
        res = step(st, "ilmacro", "ישראל: שווי הוגן לאג\"ח 10 שנים ומדד סיכון מאקרו (מודל פורטה)", ilmacro.run)
        if res:
            st.add("ilmacro", "ישראל: שווי הוגן לאג\"ח 10 שנים ומדד סיכון מאקרו (מודל פורטה)", True, res[0]["mri"]["last"]["month"], res[1])
        # 10c. Marketing tab: the mega caps and the held stocks (day / month / year), news headlines per held company,
        # and the Israeli corporate spread over government bonds (Tel Bond indices)
        res = step(st, "mkt_px", "שיווק: מחירי המניות הגדולות והאחזקות", lambda: marketing.update_prices())
        if res:
            st.add("mkt_px", "שיווק: מחירי המניות הגדולות והאחזקות", True, max((v["date"] for v in res[0]["items"].values()), default=None), res[1])
        res = step(st, "mkt_news", "שיווק: כותרות לחברות בתיק (Google News)", lambda: marketing.update_news())
        if res:
            st.add("mkt_news", "שיווק: כותרות לחברות בתיק (Google News)", True, res[0]["asof"][:10], res[1])
        res = step(st, "mkt_spread", "שיווק: מרווח אג\"ח קונצרני בישראל (תל בונד)", lambda: marketing.update_spreads())
        if res:
            st.add("mkt_spread", "שיווק: מרווח אג\"ח קונצרני בישראל (תל בונד)", True, res[0], res[1])
        res = step(st, "mkt_housing", "שיווק: נדל\"ן, משכנתאות ובנקים (בנק ישראל)", lambda: housing.update())
        if res:
            st.add("mkt_housing", "שיווק: נדל\"ן, משכנתאות ובנקים (בנק ישראל)", True, housing.last_period(res[0]), res[1])
        res = step(st, "rs", "RS לכל המניות, הפקטורים והסקטורים", _rs)
        if res:
            out, msg = res
            st.add("rs", "RS לכל המניות, הפקטורים והסקטורים", True, out["asof"], msg)

    # 10b. Today's values of the US sentiment indicators during the session (shown as live until the close)
    if not offline:
        st.sources = [x for x in st.sources if x.get("key") != "live_us"]
        res = step(st, "live_us", "ערכים תוך-יומיים בארה\"ב (CNN, VIX ועוד)", liveus.run)
        if res:
            pl, msg = res
            st.add("live_us", "ערכים תוך-יומיים בארה\"ב (CNN, VIX ועוד)", True, pl["date"] if pl["v"] else None, msg)

    # 11. Build the site
    build(st, u, px)
    status = st.to_dict()
    dump_json(STATE_DIR / "status.json", status)
    print(json.dumps({"ok": status["ok"], "failed": status["failed"]}, ensure_ascii=False))
    if status["failed"]:
        print("::warning title=sources failed::" + ", ".join(status["failed"]))
    return 0


def vix_futures_spread() -> tuple[str, str]:
    """vix_fut_max: the highest settle among the monthly VX contracts each day (full history on the first run,
    then the last two weeks). vix_fut_spread: (highest contract / spot VIX - 1) x 100. Negative = spot VIX above
    every futures contract, i.e. the whole curve is inverted."""
    cur = read_series("vix_fut_max")
    full = len(cur) < 2500   # the stored history starts 2013-05-20: Cboe's early-2013 files carry no settle prices
    since = None if full else (dt.date.fromisoformat(max(cur)) - dt.timedelta(days=14)).isoformat()
    res = sources.vix_futures(since)
    rep = merge_series("vix_fut_max", res["max"])
    vix, mx = read_series("vix"), read_series("vix_fut_max")
    spread = {d: round((v / vix[d] - 1) * 100, 2) for d, v in mx.items() if vix.get(d, 0) > 0}
    if not spread:
        raise ValueError("no day with both spot VIX and a futures curve")
    merge_series("vix_fut_spread", spread)
    last = max(spread)
    msg = (f"{'היסטוריה מלאה' if full else 'עדכון'}: {res['files']} חוזים, {rep['added']} ימים חדשים · "
           f"{last}: {spread[last]:+.1f}% ({res['n'].get(last, '—')} חוזים)")
    if res["missing"]:
        msg += " · חסרים: " + ", ".join(res["missing"])
    return last, msg


def cot_update() -> tuple[str | None, str, list[str]]:
    """Full history from 2006 on the first run, then the last 8 weeks (CFTC revises recent reports)."""
    cur = read_series("cot_sp_spec")
    since = None if len(cur) < 500 else (dt.date.fromisoformat(max(cur)) - dt.timedelta(days=56)).isoformat()
    data, notes = sources.cot_legacy(since)
    added = 0
    for sid, pts in data.items():
        rep = merge_series(sid, pts)
        if sid.endswith("_spec"):
            added += rep["added"]
    last = max((max(v) for k, v in data.items() if k.endswith("_spec") and v), default=None)
    msg = (f"{'היסטוריה מ-2006' if since is None else 'עדכון'} · {added} דוחות חדשים"
           + (f" · S&P 500: {data['cot_sp_spec'][last]:+,} חוזים" if last and last in data.get('cot_sp_spec', {}) else "")
           + (" · נכשלו: " + "; ".join(notes) if notes else ""))
    return last, msg, notes


def summation_from_oscillator() -> None:
    """McClellan Summation by stock count: the running total of the stored S&P 500 McClellan Oscillator."""
    mco = read_series("sp_mco")
    if not mco:
        return
    tot, out = 0.0, {}
    for d in sorted(mco):
        tot += mco[d]
        out[d] = round(tot, 1)
    from .common import write_series
    write_series("sp_mcsi", out)


def build(st: Status, u: dict, px) -> None:
    inds = json.loads(CONFIG.read_text(encoding="utf-8")) + macro.indicator_defs() + israel.indicator_defs()
    tmp = SITE_DIR.with_name("site.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "data").mkdir(parents=True)
    shutil.copy(ROOT / "web" / "index.html", tmp / "index.html")
    if (ROOT / "web" / "vendor").exists():
        shutil.copytree(ROOT / "web" / "vendor", tmp / "vendor")
    (tmp / "robots.txt").write_text("User-agent: *\nDisallow: /\n")
    if (ROOT / "web" / "calendar").exists():   # the economic calendar app and its data (weekly task + live.json)
        shutil.copytree(ROOT / "web" / "calendar", tmp / "calendar")
        if (ROOT / "data" / "calendar").exists():
            shutil.copytree(ROOT / "data" / "calendar", tmp / "calendar" / "data")
    epoch = dt.date(1970, 1, 1)
    series = {}
    summation_from_oscillator()
    try:
        israel.finish()
    except Exception:
        traceback.print_exc()
    for ind in inds:
        if ind.get("derive") or ind.get("tab"):
            continue
        for sid in [ind["id"]] + [p["id"] for p in ind.get("parts", [])]:   # parts: the bars drawn under the line
            s = read_series(sid)
            if not s:
                continue
            ks = sorted(s)
            series[sid] = {"t": [(dt.date.fromisoformat(k) - epoch).days for k in ks], "v": [s[k] for k in ks]}
    dump_json(tmp / "data" / "series.json", series)
    status = st.to_dict()
    dump_json(tmp / "data" / "meta.json", {"built": status["finished"], "status": status, "indicators": inds, "macro": macro.site_meta()})
    curve_file = ROOT / "data" / "derived" / "curve.json"
    il_pay = israel.site_payload()
    try:   # candles for each Israeli stock (data/ohlc/<symbol>.json) and the chart headers (items in israel.json)
        il_files, il_pay["items"] = israel.chart_payloads()
        (tmp / "data" / "ohlc").mkdir(parents=True, exist_ok=True)
        for sym, rec in il_files.items():
            dump_json(tmp / "data" / "ohlc" / markets.ohlc_file(sym), rec)
    except Exception:
        traceback.print_exc()
    dump_json(tmp / "data" / "israel.json", il_pay)
    try:   # "גרפים - ישראל": the bars of every TASE share (data/ilc/<symbol>.json) and the grid's index
        ilc_files, ilc_idx = ilcharts.site_files()
        for name, rec in ilc_files.items():
            dump_json(tmp / "data" / "ilc" / name, rec)
        if ilc_idx:
            dump_json(tmp / "data" / "ilc" / "index.json", ilc_idx)
    except Exception:
        traceback.print_exc()
    try:   # the statistics tab: data/stats_<cty>.json and each stock's closes for its rolling chart (data/stv/<cty>/)
        for rel, obj in stats.site_files().items():
            dump_json(tmp / "data" / rel, obj)
    except Exception:
        traceback.print_exc()
    jp = jkp.site_payload()   # Israeli factors (JKP, and Forte's estimate for the later months), Momentum tab, Israel
    if jp:
        dump_json(tmp / "data" / "jkp_il.json", jp)
    an_file = analogs.OUT
    dump_json(tmp / "data" / "macro.json", {"series": macro.payload(),
                                             "analogs": json.loads(an_file.read_text(encoding="utf-8")) if an_file.exists() else {},
                                             "drivers": json.loads(drivers.OUT.read_text(encoding="utf-8")) if drivers.OUT.exists() else {},
                                             "curve": json.loads(curve_file.read_text(encoding="utf-8")) if curve_file.exists() else {},
                                             # GPU rental prices: momentum, signals and Polymarket's months (macro tab + marketing tab)
                                             "compute": {k: v for k, v in json.loads(compute.OUT.read_text(encoding="utf-8")).items() if k != "pmHist"}
                                             if compute.OUT.exists() else {},
                                             # rate expectations (paths by meeting) and the latest RAM prices with the source's own change
                                             "rexp": json.loads(rexp.OUT.read_text(encoding="utf-8")) if rexp.OUT.exists() else {},
                                             "ram": json.loads(ram.OUT.read_text(encoding="utf-8")) if ram.OUT.exists() else {}})
    ev_file = ROOT / "config" / "events.jsonl"   # curated market events for the peaks and troughs of the charts
    if ev_file.exists():
        evs = [json.loads(x) for x in ev_file.read_text(encoding="utf-8").splitlines() if x.strip()]
        dump_json(tmp / "data" / "events.json", {"events": evs})
    try:   # the marketing tab: holdings, profiles, prices, headlines, stories and the held companies' reports
        dump_json(tmp / "data" / "marketing.json", marketing.build_payload())
    except Exception:
        traceback.print_exc()
    mom_file = ROOT / "data" / "derived" / "sp_momentum.json"
    if mom_file.exists():
        mom = json.loads(mom_file.read_text(encoding="utf-8"))
        if usflows.OUT.exists():   # where money flows in the US: the actual layer next to the estimate (mom["flows"])
            try:
                mom["etf"] = json.loads(usflows.OUT.read_text(encoding="utf-8"))
            except Exception:
                traceback.print_exc()
        dump_json(tmp / "data" / "momentum.json", mom)
    if liveus.OUT.exists():
        shutil.copy(liveus.OUT, tmp / "data" / "live_us.json")
    rs_file = ROOT / "data" / "derived" / "rs.json"
    if rs_file.exists():
        shutil.copy(rs_file, tmp / "data" / "rs.json")
    if not px.empty:
        mk = markets.build_markets(px, u)
        cmf_file = ROOT / "data" / "derived" / "cmf.json"
        if cmf_file.exists():
            for sym, rec in json.loads(cmf_file.read_text(encoding="utf-8")).items():
                if sym in mk["items"]:
                    mk["items"][sym]["cmf"] = rec
        etf_file = ROOT / "data" / "derived" / "rs_etf.json"
        if etf_file.exists():
            etf = json.loads(etf_file.read_text(encoding="utf-8"))
            mk["rs"] = {k: etf.get(k) for k in ("asof", "from", "to", "prevAsof", "method")}
            for sym, rec in etf.get("items", {}).items():
                if sym in mk["items"]:
                    mk["items"][sym]["rs"] = rec
        dump_json(tmp / "data" / "markets.json", mk)
        dump_json(tmp / "data" / "ticker.json", markets.ticker_payload(px, u))
        dump_json(tmp / "data" / "prices.json", markets.prices_payload(px, u=u))
        try:   # candles for the index charts (data/ohlc/<symbol>.json, loaded when a chart opens)
            (tmp / "data" / "ohlc").mkdir(parents=True, exist_ok=True)
            for sym, rec in markets.ohlc_payloads(px, u=u).items():
                dump_json(tmp / "data" / "ohlc" / markets.ohlc_file(sym), rec)
        except Exception:
            traceback.print_exc()
    shutil.rmtree(SITE_DIR, ignore_errors=True)
    tmp.rename(SITE_DIR)


if __name__ == "__main__":
    sys.exit(run(offline="--offline" in sys.argv, live="--live" in sys.argv))
