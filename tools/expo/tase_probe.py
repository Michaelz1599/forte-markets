"""One-off probe (to be removed): the request body of TASE's index/components API, from GitHub's runners."""
import json, re, requests
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
     "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL", "Origin": "https://market.tase.co.il",
     "Referer": "https://market.tase.co.il/", "Content-Type": "application/json"}
s = requests.Session()
t = s.get("https://market.tase.co.il/main-JPYF42CD.js", headers={"User-Agent": H["User-Agent"]}, timeout=60).text
for key in ["index/components\"", "index/components'", "index/components`", "export/indexcomponents", "componentsdeftradedate"]:
    for m in list(re.finditer(re.escape(key), t))[:3]:
        print(f"--- {key} @{m.start()}: " + t[max(0, m.start() - 500): m.start() + 300].replace("\n", " "))
U = "https://api.tase.co.il/api/index/components"
bodies = [{"oId": "137", "lang": "0"}, {"oId": 137, "lang": "0", "pageNum": 1, "TotalRec": 1},
          {"indexId": 137, "lang": 0}, {"IndexId": "137", "Lang": "0"}, {"indexId": "137", "lang": "0", "date": ""},
          {"oId": "137", "lang": "1", "pType": 1}]
for b in bodies:
    r = s.post(U, json=b, headers=H, timeout=30)
    print(f"== {json.dumps(b)}: {r.status_code} {len(r.content)}B :: {r.text[:700]}")
