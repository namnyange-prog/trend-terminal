"""한국 과거 시세 출처 점검: 상장폐지 종목까지 든 일별 자료를 어디서 받을 수 있는지(백테스트 생존 편향 해소용)."""
import io
import sys
import time
import traceback

import requests

UA = {"User-Agent": "Mozilla/5.0"}


def head(url):
    try:
        r = requests.get(url, headers=UA, timeout=30)
        body = r.content
        lines = body.count(b"\n")
        print(f"  {r.status_code} {len(body):>10,}B {lines:>6} lines  {url}")
        return r.status_code, body
    except Exception as e:  # noqa: BLE001
        print(f"  ERR {e!r}  {url}")
        return None, b""


print("[1] FinanceData fdr_krx_data_cache 일별 전 종목 파일")
base = "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/data/listing/krx/{d}.csv"
for d in ["2012-01-02", "2014-01-02", "2015-06-01", "2016-01-04", "2018-01-02", "2019-07-01", "2020-01-02", "2021-01-04",
          "2022-01-03", "2023-01-02", "2024-01-02", "2025-01-02", "2025-06-02", "2026-01-02", "2026-12-07"]:
    st, b = head(base.format(d=d))
    if st == 200 and b:
        print("     첫 줄:", b.split(b"\n")[0][:200])
print("[1b] 다른 경로 후보")
for u in ["https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/README.md",
          "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/data/listing/krx-delisting.csv",
          "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/refs/heads/master/data/listing/krx_delisting.csv",
          "https://raw.githubusercontent.com/FinanceData/marcap/master/data/marcap-2015.parquet",
          "https://raw.githubusercontent.com/HAPPYDDSWORLD/marcap/master/data/marcap-2018.csv.gz",
          "https://raw.githubusercontent.com/HAPPYDDSWORLD/marcap/master/README.md"]:
    st, b = head(u)
    if st == 200 and u.endswith(".md"):
        print(b.decode("utf-8", "ignore")[:1500])

print("[2] pykrx")
try:
    from pykrx import stock
    t0 = time.time()
    df = stock.get_market_ohlcv("20150105", market="ALL")
    print("  20150105 전 종목:", df.shape, f"{time.time() - t0:.1f}s")
    print(df.head(3))
    t0 = time.time()
    df = stock.get_market_ohlcv("20140102", "20140131", "005930", adjusted=True)
    print("  005930 수정주가:", df.shape, f"{time.time() - t0:.1f}s")
    print(df.head(3))
    t0 = time.time()
    tl = stock.get_market_ticker_list("20150105", market="ALL")
    print("  20150105 종목 수:", len(tl), f"{time.time() - t0:.1f}s")
except Exception:  # noqa: BLE001
    traceback.print_exc(limit=3)

print("[3] FinanceDataReader 상장폐지 목록·시세")
try:
    import FinanceDataReader as fdr
    t0 = time.time()
    dl = fdr.StockListing("KRX-DELISTING")
    print("  상장폐지 목록:", dl.shape, f"{time.time() - t0:.1f}s", list(dl.columns)[:12])
    print(dl.tail(5).to_string()[:1500])
    if len(dl):
        dl = dl.sort_values(dl.columns[[c.lower().startswith("delist") for c in dl.columns].index(True)] if any(c.lower().startswith("delist") for c in dl.columns) else dl.columns[0])
        for code in list(dl.iloc[-40:, 0])[:6]:
            for src in (code, f"KRX:{code}", f"NAVER:{code}"):
                try:
                    x = fdr.DataReader(src, "2018-01-01")
                    print(f"   {src}: {x.shape} {x.index.min() if len(x) else ''}~{x.index.max() if len(x) else ''}")
                except Exception as e:  # noqa: BLE001
                    print(f"   {src}: 실패 {str(e)[:120]}")
except Exception:  # noqa: BLE001
    traceback.print_exc(limit=3)
sys.exit(0)
