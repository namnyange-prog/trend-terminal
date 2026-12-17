"""사후 확인(증거 아님): 개발 단계에서 탈락한 후보가 2024년 이후 어땠는지. 여기서 좋아 보여도 다음 가설일 뿐."""
import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, strats as T
D = A.load("perp"); e = "2026-11-30"; print("== 탈락 후보 포함 전체, 2024-01~2026-11 (사후)"); S = T.perp(D); X = {}
for n, W in S.items():
    x = A.run(D, T.final(D, W, n)); X[n] = x
    print(A.line(n, x, "2024-01-01", e), "| 2021~26", [round(((1 + x.net[f"{y}-01-01":min(f"{y}-12-31", e)]).prod() - 1) * 100) for y in range(2021, 2027)])
for n in ("8 새 상장 숏 + BTC 롱", "9 알트 전체 숏 + BTC 롱"):
    W = T.final(D, S[n], n).fillna(0); print("==", n)
    for c in (.002, .004, .006): print("  비용", c, A.line("", A.run(D, W, c), "2024-01-01", e))
    print("   전체 2021-01~", A.line("", X[n], "2021-01-01", e)); g = (W.shift() * D.R.fillna(0))["2024-01-01":e]
    print("   나쁜 날", {str(k.date()): round(v * 100, 1) for k, v in g.sum(axis=1).nsmallest(4).items()}, "하루에 한 종목 최대 손실", {(str(k[0].date()), k[1]): round(v * 100, 1) for k, v in g.stack().nsmallest(4).items()})
    s = g.drop(columns="BTCUSDT").sum(); print("   알트 쪽 합", round(s.sum() * 100), "BTC 쪽", round(g.BTCUSDT.sum() * 100), "이익 종목 비율", round((s[s != 0] > 0).mean(), 2))
