#!/usr/bin/env python3
"""Should expo-daily build now? (standard library only, runs before anything is installed)

expo-daily is started after every run of the main pipeline and by a few backup slots, because GitHub starts scheduled
runs hours late. This gate lets a run through only when data/expo/market.json is not yet as of the last finished US
session: the last weekday whose 16:20 New York time has passed. It also stops once a build ran after that close
without reaching it (a US holiday), so a holiday does not rebuild on every trigger.
Prints skip=true|false (append it to $GITHUB_OUTPUT). With --il: the same for data/expo/il.json and the TASE session
(Monday to Friday since 2026; built from 17:45 Israel time, 14:30 on Friday), printed as skip_il=...
"""
import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
CLOSE = dt.time(16, 20)
IL = ZoneInfo("Asia/Jerusalem")


def il_close(d: dt.date) -> dt.time:
    return dt.time(14, 30) if d.weekday() == 4 else dt.time(17, 45)


def last_session_il(now_il: dt.datetime) -> dt.date:
    d = now_il.date()
    if now_il.weekday() >= 5 or now_il.time() < il_close(d):
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def last_session(now_ny: dt.datetime) -> dt.date:
    d = now_ny.date()
    if now_ny.weekday() >= 5 or now_ny.time() < CLOSE:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def decide(market: dict, now_utc: dt.datetime, il: bool = False) -> tuple[bool, str]:
    exp = last_session_il(now_utc.astimezone(IL)) if il else last_session(now_utc.astimezone(NY))
    asof = market.get("asof") or ""
    if asof >= exp.isoformat():
        return True, f"up to date: asof {asof}, last US session {exp}"
    built = market.get("built") or ""
    try:
        b = dt.datetime.strptime(built, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return False, f"no build time; asof {asof}, last US session {exp}"
    if b >= (dt.datetime.combine(exp, il_close(exp), IL) if il else dt.datetime.combine(exp, CLOSE, NY)):
        return True, f"built {built} after the {exp} close without data for it (holiday?)"
    return False, f"stale: asof {asof}, last US session {exp}"


if __name__ == "__main__":
    il = "--il" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--il"]
    p = Path(args[0] if args else ("data/expo/il.json" if il else "data/expo/market.json"))
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        m = {}
    skip, why = decide(m, dt.datetime.now(dt.timezone.utc), il)
    print(("IL: " if il else "US: ") + why, file=sys.stderr)
    print(f"skip{'_il' if il else ''}={'true' if skip else 'false'}")
