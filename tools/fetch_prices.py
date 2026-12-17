"""긴 일봉(수정 종가)을 받아 실행 기록에 압축 덤프로 찍습니다(공개 시세만). BT_DUMP prices i/n <base64(gzip(json))>"""
import base64, gzip, json, sys
import yfinance as yf
T = sys.argv[1].split(",")
out = {}
for i in range(0, len(T), 10):
    ch = T[i:i + 10]
    d = yf.download(ch, start="1995-01-01", auto_adjust=True, progress=False, group_by="column", threads=True)["Close"]
    for t in ch:
        if t in d.columns:
            s = d[t].dropna()
            if len(s) > 100:
                out[t] = [[str(k.date()), float(f"{v:.6g}")] for k, v in s.items()]
    print({t: (out[t][0][0], len(out[t])) if t in out else None for t in ch}, flush=True)
b = base64.b64encode(gzip.compress(json.dumps(out).encode())).decode()
parts = [b[i:i + 60000] for i in range(0, len(b), 60000)]
for i, p in enumerate(parts, 1):
    print(f"BT_DUMP prices {i}/{len(parts)} {p}", flush=True)
