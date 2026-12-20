#!/usr/bin/env python3
"""Should the stats workflow fetch US closes now? (standard library only, runs before anything is installed)

The workflow starts after every run of the main pipeline and from a few backup slots, because GitHub starts scheduled
runs late. This lets a run through only when data/derived/stats_us_state.json is not yet as of the last finished US
session (the last weekday whose 16:20 New York time has passed), and stops once a run after that close found nothing
newer (a US holiday), so a holiday does not download again on every trigger. Prints skip=true|false.
"""
import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
CLOSE = dt.time(16, 20)
STATE = Path(__file__).resolve().parents[2] / "data" / "derived" / "stats_us_state.json"


def last_session(now_ny: dt.datetime) -> dt.date:
    d = now_ny.date()
    if now_ny.weekday() >= 5 or now_ny.time() < CLOSE:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def decide(state: dict, now_utc: dt.datetime) -> tuple[bool, str]:
    exp = last_session(now_utc.astimezone(NY))
    asof = state.get("asof") or ""
    if asof >= exp.isoformat():
        return True, f"up to date: asof {asof}, last US session {exp}"
    if state.get("pending"):
        return False, f"{len(state['pending'])} symbols still to download"
    try:
        b = dt.datetime.strptime(state.get("built") or "", "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return False, f"no build time; asof {asof}, last US session {exp}"
    if b >= dt.datetime.combine(exp, CLOSE, NY) + dt.timedelta(hours=1):
        return True, f"ran {state.get('built')} after the {exp} close without data for it (holiday?)"
    return False, f"stale: asof {asof}, last US session {exp}"


if __name__ == "__main__":
    st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    skip, why = decide(st, dt.datetime.now(dt.timezone.utc))
    print(why, file=sys.stderr)
    print(f"skip={'true' if skip else 'false'}")
