"""One-off probe (to be removed): TASE index names, from GitHub's runners."""
import json, time, requests
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
     "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL", "Origin": "https://market.tase.co.il",
     "Referer": "https://market.tase.co.il/", "Content-Type": "application/json"}
s = requests.Session()
def show(tag, r): print(f"== {tag}: {r.status_code} {len(r.content)}B :: {r.text[:300]}")
for oid in [149]:
    show("GET details", s.get(f"https://api.tase.co.il/api/index/details?oId={oid}&lang=0", headers=H, timeout=30))
    show("POST details", s.post("https://api.tase.co.il/api/index/details", json={"oId": oid, "lang": "0"}, headers=H, timeout=30))
    show("POST majordata", s.post("https://api.tase.co.il/api/index/majordata", json={"oId": oid, "lang": "0"}, headers=H, timeout=30))
    show("POST indexhistory/inday", s.post("https://api.tase.co.il/api/indexhistory/inday", json={"oId": oid, "lang": "0"}, headers=H, timeout=30))
    show("POST historyeod p1", s.post("https://api.tase.co.il/api/index/historyeod", json={"pType": 1, "oId": oid, "pageNum": 1, "TotalRec": 1, "lang": "0"}, headers=H, timeout=30))
for u in ["https://api.tase.co.il/api/index/indiceslist", "https://api.tase.co.il/api/index/list", "https://api.tase.co.il/api/content/indiceslist"]:
    show("POST " + u, s.post(u, json={"lang": "0"}, headers=H, timeout=30))
