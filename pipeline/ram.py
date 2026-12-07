"""RAM (DRAM) prices: the spot price of memory chips and modules, the contract price the makers charge PC and server
makers, and what a gigabyte costs in US retail. Macro tab, general section "ram" (both country views).

Sources (free, no key):
  DRAMeXchange (TrendForce)  the public homepage www.dramexchange.com: the DRAM spot table (chips, three sessions a
                             day on Taiwan business days, "Session Average" of the latest session) and the module spot
                             table (weekly). /Home/HomePrice?Source=NationalDramContract, the JSON behind the homepage's
                             contract table (twice a month). DRAMeXchange sells the history to members only (the
                             chart.php history answers "Only for MI members"), so data/series/ram_*.csv start with the
                             first run and grow with every run, as the GPU prices do.
  RamRadar                   ramradar.app/api/market-trends: the median price per GB of the DDR5 and DDR4 kits it
                             tracks at US retailers (Newegg, eBay and others), daily, about six months back.
Which item feeds which series: the series of config/macro.json with "calc": "ram" (ram_src = spot | module | contract |
ramradar, ram_key = DRAMeXchange's item id, or ddr5 / ddr4). Each day keeps the latest reading of that day (Taiwan
date for DRAMeXchange); the homepage's reported change from the previous session goes to data/derived/ram.json."""
from __future__ import annotations

import datetime as dt
import html as htmlmod
import json
import re

from .common import ROOT, dump_json, get, merge_series, save_probe

MACRO_CFG = ROOT / "config" / "macro.json"
OUT = ROOT / "data" / "derived" / "ram.json"
HOME = "https://www.dramexchange.com/"
CONTRACT = "https://www.dramexchange.com/Home/HomePrice"
RAMRADAR = "https://ramradar.app/api/market-trends"
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
SECTIONS = {"spot": ("DRAM Spot Price", "tb_NationalDramSpotPrice"), "module": ("Module Spot Price", "tb_ModuleSpotPrice")}


def items() -> list[dict]:
    cfg = json.loads(MACRO_CFG.read_text(encoding="utf-8"))
    return [s for s in cfg["series"] if s.get("calc") == "ram"]


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", "").replace("%", "").strip())
    except (AttributeError, ValueError):
        return None


def _stamp(text: str) -> str | None:
    """'Last Update: Dec.7 2026    14:40 (GMT+8)' -> '2026-12-07' (the Taiwan date)."""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s*(\d{1,2})\s+(\d{4})", text or "")
    if not m or m.group(1).lower() not in MONTHS:
        return None
    return dt.date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()


def parse_home(page: str) -> dict[str, dict]:
    """{"spot:475": {name, hi, lo, avg, chg, date}, "module:21": ...} from the homepage tables."""
    out = {}
    for src, (title, tbody) in SECTIONS.items():
        i = page.find(f">{title}<")
        if i < 0:
            continue
        j = page.find(f'id="{tbody}"', i)
        if j < 0:
            continue
        date = _stamp(re.sub(r"\s+", " ", page[i:j]).split("Last Update", 1)[-1])
        k = page.find("</tbody>", j)
        for row in re.findall(r"<tr>(.*?)</tr>", page[j:k], re.S):
            if "tab_tr_gray2" not in row:
                continue
            name = " ".join(htmlmod.unescape(re.sub(r"<[^>]+>", " ", row.split("</td>", 1)[0])).split())
            vals = [_num(v) for v in re.findall(r'<td class="tab_tr_gray">\s*([-\d.,]+)\s*</td>', row)]
            chg = re.search(r'tab_tr_font9">.*?([-+]?\d[\d.,]*)\s*%', row, re.S)
            typ = re.search(r"type=(\d+)", htmlmod.unescape(row))
            if len(vals) < 5 or vals[4] is None or not typ:
                continue
            out[f"{src}:{typ.group(1)}"] = {"name": name, "hi": vals[0], "lo": vals[1], "avg": vals[4],
                                            "chg": _num(chg.group(1)) if chg else None, "date": date}
    return out


def fetch_home() -> dict[str, dict]:
    r = get(HOME, timeout=60, tries=2)
    got = parse_home(r.text)
    if not any(k.startswith("spot:") for k in got):
        save_probe("dramexchange_home", r.text[:60000], 60000)
        raise ValueError("DRAMeXchange: no spot table")
    return got


def fetch_contract() -> dict[str, dict]:
    js = get(CONTRACT, params={"Source": "NationalDramContract"}, timeout=60, tries=2, expect_json=True,
             headers={"Referer": HOME, "X-Requested-With": "XMLHttpRequest"})
    out = {}
    for x in js if isinstance(js, list) else []:
        avg = x.get("show_avg")
        if avg is None:
            continue
        out[f"contract:{x.get('show_listid')}"] = {"name": x.get("show_name"), "hi": x.get("show_hi"), "lo": x.get("show_lo"), "avg": float(avg),
                                                   "chg": x.get("show_avg_change"), "date": str(x.get("show_day") or "")[:10] or None}
    if not out:
        raise ValueError("DRAMeXchange contract: empty")
    return out


def fetch_ramradar() -> dict[str, dict[str, float]]:
    js = None
    for params in ({"range": "all"}, None):
        try:
            js = get(RAMRADAR, params=params, timeout=40, tries=2, expect_json=True)
            if isinstance(js, dict) and js.get("ddr5"):
                break
        except Exception:
            js = None
    if not isinstance(js, dict):
        raise ValueError("RamRadar: no data")
    out = {}
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    for gen in ("ddr5", "ddr4"):
        rows = [p for p in js.get(gen) or [] if str(p.get("date", ""))[:4].isdigit() and str(p["date"])[:10] < today]   # today is still filling in
        counts = sorted(p.get("productCount") or 0 for p in rows[-30:])
        floor = 0.6 * counts[len(counts) // 2] if counts else 0
        pts = {}
        for p in rows:
            v = p.get("medianPricePerGb", p.get("avgPricePerGb"))
            if isinstance(v, (int, float)) and 0 < v < 1000 and (p.get("productCount") or 0) >= floor:   # a thin day is a different mix
                pts[str(p["date"])[:10]] = round(float(v), 4)
        out[gen] = pts
    return out


def run() -> tuple[dict, str]:
    its = items()
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    got, failed = {}, []
    for name, fn in (("DRAMeXchange", fetch_home), ("חוזים", fetch_contract)):
        try:
            got.update(fn())
        except Exception as e:
            failed.append(f"{name}: {type(e).__name__} {str(e)[:80]}")
    retail = {}
    if any(s.get("ram_src") == "ramradar" for s in its):
        try:
            retail = fetch_ramradar()
        except Exception as e:
            failed.append(f"RamRadar: {type(e).__name__} {str(e)[:80]}")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    snap = dict(old.get("items") or {})
    n = 0
    for s in its:
        sid = s["id"]
        if s["ram_src"] == "ramradar":
            pts = retail.get(s["ram_key"]) or {}
            if pts:
                merge_series(sid, pts)
                n += 1
                d = max(pts)
                prev = [x for x in sorted(pts) if x < d]
                snap[sid] = {"avg": pts[d], "date": d, "chg": round((pts[d] / pts[prev[-1]] - 1) * 100, 2) if prev and pts[prev[-1]] else None, "seen": now}
            continue
        x = got.get(f"{s['ram_src']}:{s['ram_key']}")
        if not x or not x.get("date"):
            continue
        merge_series(sid, {x["date"]: round(float(x["avg"]), 4)})
        snap[sid] = {**x, "seen": now}
        n += 1
    if not n:
        raise ValueError("; ".join(failed) or "no RAM prices")
    out = {"asof": now, "items": snap,
           "src": {"spot": "https://www.dramexchange.com/", "contract": "https://www.trendforce.com/price/dram/dram_contract", "retail": "https://ramradar.app"}}
    dump_json(OUT, out)
    d5 = snap.get("ram_ddr5_16gb")
    msg = f"{n}/{len(its)} מחירים" + (f" · DDR5 16Gb ${d5['avg']:.2f} ({d5['date']})" if d5 else "") + (f" · חסרים: {'; '.join(failed)}" if failed else "")
    return out, msg


def last_date(out: dict) -> str | None:
    return max((x.get("date") or "" for x in (out.get("items") or {}).values()), default=None) or None
