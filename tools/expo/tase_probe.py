"""One-off probe (to be removed): TASE index numbers and paging of index/components, from GitHub's runners."""
import json, time, requests
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
     "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL", "Origin": "https://market.tase.co.il",
     "Referer": "https://market.tase.co.il/", "Content-Type": "application/json"}
s = requests.Session()
U = "https://api.tase.co.il/api/index/components"
def comp(oid, page=1):
    r = s.post(U, json={"oId": oid, "lang": "0", "pageNum": page, "TotalRec": 1}, headers=H, timeout=30)
    return r.json() if r.status_code == 200 else {"err": r.status_code}
j = comp(137); print("TA125 p1:", len(j.get("Items", [])), "TotalRec", j.get("TotalRec"), "TradeDate", j.get("TradeDate"), j.get("TradeDateEOD"))
print("keys:", list(j["Items"][0].keys()))
n, tot = 0, 0.0
for p in range(1, 10):
    it = comp(137, p).get("Items", [])
    if not it: break
    n += len(it); tot += sum(x.get("Weight") or 0 for x in it)
print("TA125 all pages:", n, "weight sum", round(tot, 3))
for oid in list(range(140, 200)) + list(range(600, 610)) + [705, 706, 707, 708, 709, 710, 711, 712]:
    j = comp(oid)
    it = j.get("Items") or []
    if it:
        print(f"oId {oid}: TotalRec {j.get('TotalRec')} first: {[x['ShortName'] for x in it[:4]]}")
    time.sleep(0.15)
