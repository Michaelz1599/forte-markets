"""Put/Call of the TA-35 index options (Sentiment tab, Israel view), from TASE's "Put VS Call" table.

TASE publish, for every trading day, each strike of every TA-35 option expiry (weeklies and monthlies) with the calls
and the puts side by side: volume in units, open positions, deals and value. The site's market pages read it from
    POST https://api.tase.co.il/api/derivatives/putvscall
    {"objId": "01", "dType": "3", "d": "MM/DD/YYYY", "qType": "1", "pageNum": n, ...}
(objId 01 = TA-35 derivatives, dType 3 = a given date, qType 1 = all expiries), 30 strikes a page. The day's totals are
the sums over all pages. The history goes back years (checked: 2016), so a backfill fills it day by day.

Kept in data/derived/il_pc_daily.csv: one row per day checked (a day without trading is kept with n = 0, so it is not
asked again). From it: il_pc5 = puts / calls over the last 5 trading days (volume in units, like CNN's 5-day Put/Call),
and il_pc_oi = open puts / open calls at the day's close.
"""
from __future__ import annotations

import csv
import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from .common import ROOT

URL = "https://api.tase.co.il/api/derivatives/putvscall"
HDR = {"Content-Type": "application/json;charset=UTF-8", "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL",
       "Origin": "https://market.tase.co.il", "Referer": "https://market.tase.co.il/",
       "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}
RAW = ROOT / "data" / "derived" / "il_pc_daily.csv"
COLS = ["date", "n", "cv", "pv", "coi", "poi", "cval", "pval"]
START = "2018-01-01"
MON_FRI = "2026-01-04"   # TASE trade Monday to Friday from this week (the first closed Sunday; Sunday to Thursday before)


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def fetch_day(day: dt.date, s: requests.Session | None = None, tries: int = 3) -> dict:
    """The day's totals over every TA-35 option ({'n': 0} when there was no trading)."""
    s = s or requests.Session()
    body = {"inQType": 1, "dType": "3", "updType": "1", "d": day.strftime("%m/%d/%Y"), "exprDate": "", "qType": "1",
            "objId": "01", "TotalRec": 1, "pageNum": 1, "lang": "0"}

    def page(n: int) -> dict:
        for k in range(tries):
            try:
                r = s.post(URL, json={**body, "pageNum": n}, headers=HDR, timeout=40)
                r.raise_for_status()
                return r.json() or {}
            except (requests.RequestException, ValueError):
                if k == tries - 1:
                    raise
                time.sleep(2 + 3 * k)
        return {}

    first = page(1)
    total = int(first.get("TotalRec") or 0)
    td = str(first.get("TradeDate") or "")
    if not total or td != day.strftime("%d/%m/%Y"):
        return {"n": 0}
    per = int(first.get("NumOfRecordsPerPage") or 30) or 30
    items = list(first.get("Items") or [])
    for n in range(2, -(-total // per) + 1):
        items += page(n).get("Items") or []
    tot = lambda k: sum(_num(r.get(k)) for r in items)
    return {"n": len(items), "cv": tot("OverallTurnOverUnits_call"), "pv": tot("OverallTurnOverUnits_put"),
            "coi": tot("OpenPositions_call"), "poi": tot("OpenPositions_put"),
            "cval": round(tot("OverallTurnOverValue_Shekel_call")), "pval": round(tot("OverallTurnOverValue_Shekel_put"))}


def read_raw() -> dict[str, dict]:
    if not RAW.exists():
        return {}
    with RAW.open(newline="") as f:
        return {r["date"]: {k: (float(r[k]) if r.get(k) not in (None, "") else None) for k in COLS[1:]} for r in csv.DictReader(f)}


def write_raw(rows: dict[str, dict]) -> None:
    RAW.parent.mkdir(parents=True, exist_ok=True)
    with RAW.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for d in sorted(rows):
            r = rows[d]
            w.writerow([d] + [("" if r.get(k) is None else int(r[k])) for k in COLS[1:]])


def candidates(start: str, end: dt.date) -> list[dt.date]:
    """Days that can be trading days: Sunday-Thursday before MON_FRI, Monday-Friday from it."""
    d, out = dt.date.fromisoformat(start), []
    cut = dt.date.fromisoformat(MON_FRI)
    while d <= end:
        wd = d.weekday()   # Monday 0 ... Sunday 6
        if (d < cut and wd not in (4, 5)) or (d >= cut and wd not in (5, 6)):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def update(budget_s: float = 120, start: str = START, threads: int = 2, today: dt.date | None = None) -> tuple[dict, str]:
    """Fetch the days not yet checked: the newest first (so the latest day is always in), then back in time, until the
    time budget ends. Today's session is asked again later in the day, so today is left for the next run unless it is
    after the close (16:00 UTC is after TASE's close of 17:25 Israel time)."""
    rows = read_raw()
    now = dt.datetime.now(dt.timezone.utc)
    today = today or now.date()
    end = today if now.hour >= 16 else today - dt.timedelta(days=1)
    todo = [d for d in candidates(start, end) if d.isoformat() not in rows]
    todo.sort(reverse=True)
    t0, done, errs = time.time(), 0, []
    sess = [requests.Session() for _ in range(max(1, threads))]

    def job(k_d):
        k, d = k_d
        return d, fetch_day(d, sess[k % len(sess)])

    i = 0
    with ThreadPoolExecutor(max_workers=max(1, threads)) as ex:
        while i < len(todo) and time.time() - t0 < budget_s:
            batch = list(enumerate(todo[i:i + max(1, threads) * 4], start=i))
            i += len(batch)
            for fut in [ex.submit(job, b) for b in batch]:
                try:
                    d, r = fut.result()
                    rows[d.isoformat()] = r
                    done += 1
                except Exception as e:   # a day that failed is asked again in the next run
                    errs.append(f"{type(e).__name__} {str(e)[:50]}")
            write_raw(rows)
    traded = [d for d, r in rows.items() if r.get("n")]
    left = len(todo) - done
    msg = (f"{len(traded)} ימי מסחר מ-{min(traded) if traded else '—'} עד {max(traded) if traded else '—'}; "
           f"{done} ימים נבדקו בריצה{f', {left} עוד לא נבדקו' if left > 0 else ''}" + (f"; שגיאות: {len(errs)} ({errs[0]})" if errs else ""))
    return rows, msg


def series(rows: dict[str, dict] | None = None) -> dict[str, dict[str, float]]:
    """il_pc5: puts / calls over the last 5 trading days (volume); il_pc_oi: open puts / open calls."""
    rows = read_raw() if rows is None else rows
    days = [(d, r) for d, r in sorted(rows.items()) if r.get("n") and (r.get("cv") or 0) > 0]
    pc5, oi = {}, {}
    for k, (d, r) in enumerate(days):
        win = days[max(0, k - 4):k + 1]
        if len(win) == 5:
            c, p = sum(x[1]["cv"] for x in win), sum(x[1]["pv"] or 0 for x in win)
            if c > 0:
                pc5[d] = round(p / c, 3)
        if (r.get("coi") or 0) > 0 and r.get("poi") is not None:
            oi[d] = round(r["poi"] / r["coi"], 3)
    return {"il_pc5": pc5, "il_pc_oi": oi}
