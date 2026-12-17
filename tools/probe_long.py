"""긴 백테스트(1995~) 자료 점검: 각 출처가 몇 년부터 있는지만 찍습니다(종목명·가격 없음)."""
import sys
import time
import traceback

import pandas as pd


def first_last(lbl, fn):
    t = time.time()
    try:
        x = fn()
        if x is None or len(x) == 0:
            print(f"  {lbl}: 없음 ({time.time() - t:.1f}s)")
            return None
        x = x.dropna(how="all")
        print(f"  {lbl}: {x.index[0].date()} ~ {x.index[-1].date()} · {len(x):,}행 ({time.time() - t:.1f}s)")
        return x
    except Exception as e:  # noqa: BLE001
        print(f"  {lbl}: 실패 {e!r}"[:300])
        return None


import FinanceDataReader as fdr  # noqa: E402
import yfinance as yf  # noqa: E402

print("[1] 네이버(fdr) 일봉이 몇 년부터 있나 — 오래된 대형주·중형주 몇 개")
for c in ["005930", "000660", "005380", "035420", "000270", "051910", "006400", "010950"]:
    first_last(f"KR {c}", lambda c=c: fdr.DataReader(c, "1990-01-01"))

print("[2] 상장폐지 목록: 폐지 연도별 개수와 시세 유무(연도별 3종목 시험)")
dl = fdr.StockListing("KRX-DELISTING")
dl["DelistingDate"] = pd.to_datetime(dl["DelistingDate"], errors="coerce")
dl["y"] = dl["DelistingDate"].dt.year
dl2 = dl[dl["Market"].isin(["KOSPI", "KOSDAQ"]) & dl["Kind"].astype(str).eq("보통주")]
print("  전체", len(dl), "보통주(코스피·코스닥)", len(dl2))
print("  폐지 연도별:", dl2.groupby("y").size().to_dict())
for y in (1996, 1998, 1999, 2001, 2003, 2006, 2009):
    s = dl2[dl2["y"] == y]["Symbol"].astype(str).head(3).tolist()
    ok = 0
    span = []
    for c in s:
        try:
            x = fdr.DataReader(c, "1990-01-01")
            if x is not None and len(x):
                ok += 1
                span.append(f"{x.index[0].year}~{x.index[-1].year}/{len(x)}")
        except Exception:  # noqa: BLE001
            pass
    print(f"  {y}년 폐지 {len(dl2[dl2['y'] == y])}개 중 시험 {len(s)}개 → 시세 있음 {ok}: {span}")

print("[3] 지수")
for nm in ("KS11", "KQ11", "KS200"):
    first_last(f"fdr {nm}", lambda nm=nm: fdr.DataReader(nm, "1990-01-01"))
for t in ("^KS11", "^NDX", "^IXIC", "QQQ", "GC=F", "KRW=X", "^GSPC"):
    first_last(f"yahoo {t}", lambda t=t: yf.download(t, start="1985-01-01", progress=False, auto_adjust=True)["Close"])

print("[4] FRED(환율·금리·금)")
for s in ("DEXKOUS", "IR3TIB01KRM156N", "INTDSRKRM193N", "IRSTCI01KRM156N", "GOLDAMGBD228NLBM"):
    first_last(f"FRED {s}", lambda s=s: fdr.DataReader(f"FRED:{s}", "1985-01-01"))

print("[5] 상장 종목 수(지금) / 네이버 1995년 이전부터 있는 비율(무작위 60개)")
lst = fdr.StockListing("KRX")
lst = lst[lst["Market"].isin(["KOSPI", "KOSDAQ"])]
smp = lst.sample(60, random_state=1)["Code"].astype(str).tolist()
yrs = []
for c in smp:
    try:
        x = fdr.DataReader(c, "1990-01-01")
        if x is not None and len(x):
            yrs.append(x.index[0].year)
    except Exception:  # noqa: BLE001
        pass
s = pd.Series(yrs)
print(f"  받은 {len(s)}개 · 첫해 분포: <=1995 {int((s <= 1995).sum())}, 1996~2000 {int(((s > 1995) & (s <= 2000)).sum())}, 2001~ {int((s > 2000).sum())}")
print("끝")
sys.exit(0)
