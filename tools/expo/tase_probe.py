"""One-off probe (to be removed): which TASE web API returns index components with weights, from GitHub's runners."""
import json, re, requests
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
     "Accept": "application/json, text/plain, */*", "Accept-Language": "he-IL", "Origin": "https://market.tase.co.il",
     "Referer": "https://market.tase.co.il/", "Content-Type": "application/json"}
s = requests.Session()
def show(tag, r):
    print(f"== {tag}: {r.status_code} {r.headers.get('content-type','')} {len(r.content)}B :: {re.sub(r'\\s+',' ', r.text[:500])}")
# 1. endpoints named in the site's scripts
try:
    r = s.get("https://market.tase.co.il/he/market_data/index/137/components", headers={k: v for k, v in H.items() if k != "Content-Type"}, timeout=30)
    show("page", r)
    js = sorted(set(re.findall(r'src="([^"]+\.js)"', r.text)))
    print("scripts:", js[:12])
    found = set()
    for u in js[:12]:
        u = u if u.startswith("http") else "https://market.tase.co.il" + ("" if u.startswith("/") else "/") + u
        try:
            t = s.get(u, timeout=30).text
            found |= set(re.findall(r'["\'`](/?api/[A-Za-z0-9_/]*[Ii]ndex[A-Za-z0-9_/]*)["\'`?]', t))
            found |= set(re.findall(r'["\'`]([A-Za-z0-9_/]*[Cc]omponent[A-Za-z0-9_/]*)["\'`?]', t))
        except Exception as e:
            print("js fail", u, e)
    print("API paths with index/component:", sorted(found)[:80])
except Exception as e:
    print("page fail", e)
# 2. candidate calls for TA-125 (137)
cands = [("POST", "https://api.tase.co.il/api/index/components", {"indexId": "137", "lang": "1"}),
         ("POST", "https://api.tase.co.il/api/index/indexcomponents", {"indexId": "137", "lang": "1"}),
         ("POST", "https://api.tase.co.il/api/index/indexcomponentsextended", {"indexId": "137", "lang": "1", "pageNum": 1}),
         ("GET", "https://api.tase.co.il/api/index/components?indexId=137&lang=1", None),
         ("GET", "https://api.tase.co.il/api/index/indexcomponents?indexId=137&lang=1", None),
         ("GET", "https://api.tase.co.il/api/index/indexcomponentsextended?indexId=137&lang=1", None),
         ("POST", "https://api.tase.co.il/api/index/weights", {"indexId": "137", "lang": "1"})]
for m, u, b in cands:
    try:
        r = s.post(u, json=b, headers=H, timeout=30) if m == "POST" else s.get(u, headers=H, timeout=30)
        show(f"{m} {u}", r)
    except Exception as e:
        print("fail", u, e)
