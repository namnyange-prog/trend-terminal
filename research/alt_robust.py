import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, strats as T, finalists as F
a, b = "2021-01-01", "2023-12-31"; DS, DP = (A.cutoff(A.load(k), b) for k in ("spot", "perp"))
sr = lambda D, W, c=.002, l=1: (lambda s: f"{s['SR']:.2f}/{s['CAGR']:.0f}%/{s['MDD']:.0f}%")(A.stat(A.run(D, A.voltarget(D, A.tranche(W, 7)), c, l).net, a, b))
print("== 최종 후보, 개발 기간"); 
for c, l in ((.002, 1), (.004, 1), (.002, 2)):
    print(f"-- 비용 {c*100:.1f}% · 지연 {l-1}일"); [print(A.line(k, x, a, b)) for k, x in F.nets(DS, DP, c, l).items()]
def top(D, n, u, look=(14, 28, 56), f=100):
    U = A.universe(D, u, 3e6, 60); m = sum(A.mom(D, x).where(U).rank(axis=1, pct=True) for x in look) / 3
    return A.invvol(D, m.where(U & (A.mom(D, 28) > 0)).rank(axis=1, ascending=False) <= n, max(.15, 1.5 / n)).mul(A.btc_up(D, f), axis=0)
print("== 흔들기(샤프/연수익/낙폭)")
print("나: 개수×대상", {(n, u): sr(DS, top(DS, n, u)) for n in (5, 10, 20) for u in (30, 50, 100)})
print("나: BTC 필터 길이", {f: sr(DS, top(DS, 10, 50, f=f)) for f in (50, 100, 150, 200)})
print("나: 강도 기간", {l: sr(DS, top(DS, 10, 50, l)) for l in ((7, 14, 28), (14, 28, 56), (28, 56, 112))})
L0 = A.LOOK
for L in ((5, 10, 20, 40), L0, (20, 40, 80, 160)):
    A.LOOK = L; print("가·다: 추세 기간", L, sr(DS, A.S_trend(DS, A.universe(DS, 50, 3e6), donch=True).mul(A.btc_up(DS), axis=0)), sr(DP, A.S_trend(DP, A.universe(DP, 100), short=True)))
A.LOOK = L0
print("가: BTC 필터 길이", {f: sr(DS, A.S_trend(DS, A.universe(DS, 50, 3e6), donch=True).mul(A.btc_up(DS, f), axis=0)) for f in (50, 100, 150, 200)})
