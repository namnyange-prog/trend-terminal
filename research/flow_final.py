"""확정안을 처음 보는 기간(2024-07~2026-11)에 한 번 적용. 이 파일을 올린 뒤에는 규칙을 바꾸지 않음.
 A 결합 모형: 거래자 행동 16개 신호, 매달 과거 자료로만 재학습(7일 예측), 14일 나눠 교체, 덜 바꾸기, 롱숏 + BTC 베타 중립
 B 쏠림 반대로: 일반 계정 롱숏비 중앙값의 90일 표준점수 반대로 알트 100개 바구니 롱/숏, 3일 나눠 교체
 C A와 B 반반(합친 뒤 변동성 20% 맞춤)"""
import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, flow as F
D = F.load(); U = A.universe(D, 100, 5e6, 60); N = F.neutral(D, F.feats(D), U); P, co = F.ml(D, N, U); a, b = "2024-07-01", "2026-11-30"
WA, WB, WN = F.book2(D, P, U, 14), F.crowd(D, U), F.crowd(D, U, neu=True)
def allr(c=.002, l=1):
    x, y = A.run(D, WA, c, l), A.run(D, WB, c, l); m = (x.net + y.net) / 2; k = (.2 / (m.rolling(60, min_periods=30).std() * 365 ** .5)).clip(upper=1.5).fillna(0).shift().fillna(0)
    return {"A 결합 모형 롱숏": x, "B 쏠림 반대로": y, "C 반반": ((x + y) / 2).mul(k, axis=0), "(참고) 추세 뺀 쏠림": A.run(D, WN, c, l)}
yr = lambda x: {y: round(((1 + x.net[max(f"{y}-01-01", "2023-01-15"):min(f"{y}-12-31", b)]).prod() - 1) * 100) for y in range(2023, 2027)}
print("== 검증", a, b)
for c, l in ((.002, 1), (.001, 1), (.004, 1), (.002, 2)):
    print(f"-- 비용 {c*100:.1f}% 지연 {l-1}일"); [print(A.line(k, x, a, b), "| 반기별", [round(((1 + x.net[p:q]).prod() - 1) * 100) for p, q in (("2024-07-01", "2024-12-31"), ("2025-01-01", "2025-06-30"), ("2025-07-01", "2025-12-31"), ("2026-01-01", "2026-06-30"), ("2026-07-01", b))]) for k, x in allr(c, l).items()]
o = allr(); print("== 해마다(2023은 1/15부터, 2024-06까지는 개발 기간)"); [print(k, yr(x)) for k, x in o.items()]
rng = np.random.default_rng(0)
for k, x in o.items():
    d = x.net[a:b].fillna(0).values; n = len(d); z = [np.prod(1 + d[(rng.integers(0, n, n // 30 + 1)[:, None] + np.arange(30)).ravel()[:n] % n]) ** (365.25 / n) - 1 for _ in range(3000)]
    print("연수익 90% 구간", k, np.percentile(z, [5, 50, 95]).round(2), "손실 확률", round(np.mean(np.array(z) < 0), 2), "| 나쁜 날", {str(q.date()): round(v * 100, 1) for q, v in x.net[a:b].nsmallest(3).items()})
Q = pd.DataFrame({k: x.net for k, x in o.items()}); Q["BTC"] = D.R.BTCUSDT; Q["바구니추세"] = A.run(D, F.basket_trend(D, U)).net; print("상관\n", Q[a:b].corr().round(2).to_string())
g = (WA.shift() * D.R.fillna(0))[a:b]; s = g.drop(columns="BTCUSDT").sum().sort_values(); print("A 기여: 합", round(s.sum() * 100), "롱", round(g.where(WA.shift() > 0).drop(columns="BTCUSDT").sum().sum() * 100), "숏", round(g.where(WA.shift() < 0).drop(columns="BTCUSDT").sum().sum() * 100), "BTC", round(g.BTCUSDT.sum() * 100), "상위5 빼면", round(s.iloc[:-5].sum() * 100), "종목 이익 비율", round((s[s != 0] > 0).mean(), 2))
Y = F.rk(F.target(D), U); print("예측력(IC, 비용 무관): 모형", {p: round(P.corrwith(Y, axis=1, method="spearman")[p:q].mean(), 3) for p, q in (("2023-01-15", "2024-06-30"), (a, "2025-06-30"), ("2025-07-01", "2026-11-22"))})
print("단일 신호 IC 개발 → 검증", {k: (round(x.corrwith(Y, axis=1, method="spearman")["2022-02-01":"2024-06-30"].mean(), 3), round(x.corrwith(Y, axis=1, method="spearman")[a:"2026-11-22"].mean(), 3)) for k, x in N.items()})
