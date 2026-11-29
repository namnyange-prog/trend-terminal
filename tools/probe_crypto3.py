import json, time, re, requests
S = requests.Session()
j = S.get("https://defillama-datasets.llama.fi/emissionsIndex", timeout=60).json()["data"]
now = time.time()
ex = [x for x in j if x.get("gecko_id") in ("arbitrum", "sui", "aptos", "starknet", "worldcoin-wld")]
for x in ex[:3]:
    print("==", x["gecko_id"], {k: x[k] for k in ("circSupply", "circSupply30d", "totalLocked", "maxSupply", "next24h", "mcap", "tokenPrice")})
    print("  unlocksPerDay type:", type(x.get("unlocksPerDay")).__name__, str(x.get("unlocksPerDay"))[:300])
    fut = [e for e in (x.get("unlockEvents") or []) if e.get("timestamp", 0) > now][:2]
    print("  future unlockEvents:", json.dumps(fut, ensure_ascii=False)[:900])
    fe = [e for e in (x.get("events") or []) if e.get("timestamp", 0) > now][:3]
    print("  future events:", json.dumps(fe, ensure_ascii=False)[:700])
print("항목 수", len(j), "미래 해제 있는 것", sum(1 for x in j if any(e.get("timestamp", 0) > now for e in (x.get("unlockEvents") or []))))
r = S.get("https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/daily/", timeout=30)
print("daily um:", re.findall(r"<Prefix>([^<]+)</Prefix>", r.text)[:20])
r = S.get("https://data.binance.vision/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-" + time.strftime("%Y-%m-%d", time.gmtime(now - 86400)) + ".zip", timeout=30)
print("어제 metrics:", r.status_code)
r = S.get("https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=2", timeout=30)
print("마지막 2봉:", [(k[0], k[4], k[6]) for k in r.json()], "now", int(now * 1000))
