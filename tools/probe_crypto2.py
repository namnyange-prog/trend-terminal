import io, re, zipfile, json, time
import requests
S = requests.Session()

def metrics_nonempty(sym, d):
    r = S.get(f"https://data.binance.vision/data/futures/um/daily/metrics/{sym}/{sym}-metrics-{d}.zip", timeout=30)
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    lines = zipfile.ZipFile(io.BytesIO(r.content)).read(zipfile.ZipFile(io.BytesIO(r.content)).namelist()[0]).decode().splitlines()
    rows = [l.split(",") for l in lines[1:]]
    filled = sum(1 for x in rows if len(x) > 6 and x[4] not in ("", '""') and x[6] not in ("", '""'))
    return f"{len(rows)}행 중 롱숏 채워진 행 {filled} 예 {rows[-1][4:8] if rows else ''}"

for d in ["2021-06-01", "2021-12-01", "2022-03-01", "2022-06-01", "2023-01-01", "2024-01-01", "2025-06-01"]:
    print("ETH metrics", d, metrics_nonempty("ETHUSDT", d))
print("SOL 2023-06-01", metrics_nonempty("SOLUSDT", "2023-06-01"))
for p in ["data/futures/um/monthly/metrics/", "data/futures/um/monthly/"]:
    r = S.get("https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=" + p, timeout=30)
    print("S3", p, r.status_code, re.findall(r"<Prefix>([^<]+)</Prefix>", r.text)[:12])
t = time.time(); n = 0
for d in ["2025-01-0%d" % i for i in range(1, 10)]:
    n += S.get(f"https://data.binance.vision/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-{d}.zip", timeout=30).status_code == 200
print(f"순차 9파일 {time.time()-t:.1f}s ok {n}")
r = S.get("https://defillama-datasets.llama.fi/emissionsIndex", timeout=60); j = r.json()
data = j.get("data", [])
print("emissionsIndex keys:", list(j.keys()), "항목", len(data))
print("첫 항목 키:", list(data[0].keys()))
ex = next((x for x in data if x.get("nextEvent") or x.get("events") or x.get("upcomingEvent")), data[0])
print("예시:", json.dumps({k: (v if not isinstance(v, list) else v[:2]) for k, v in ex.items()}, ensure_ascii=False)[:900])
r = S.get("https://defillama-datasets.llama.fi/emissions/arbitrum", timeout=60); a = r.json()
print("arbitrum keys:", list(a.keys()), "| metadata:", json.dumps(a.get("metadata", {}), ensure_ascii=False)[:600])
r = S.get("https://api.llama.fi/protocols", timeout=60); pr = r.json()
print("protocols 키 예:", [k for k in pr[0].keys()][:40])
print("gecko_id 있는 것:", sum(1 for p in pr if p.get("gecko_id")), "symbol 있는 것:", sum(1 for p in pr if p.get("symbol") not in (None, "-")))
r = S.get("https://api.llama.fi/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true&dataType=dailyRevenue", timeout=60)
f = r.json()["protocols"]
print("fees 항목 키:", list(f[0].keys())[:40])
r = S.get("https://api.llama.fi/summary/fees/uniswap?dataType=dailyRevenue", timeout=60)
print("summary uniswap:", r.status_code, list(r.json().keys())[:20], len(r.json().get("totalDataChart") or []))
