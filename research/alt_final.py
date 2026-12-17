"""검증: 확정된 후보를 처음 보는 기간(2024-01~2026-11)과 앞선 기간(2019-07~2020-12, 현물)에 그대로 적용."""
import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, strats as T, finalists as F
DS, DP = A.load("spot"), A.load("perp"); e = "2026-11-30"; o = F.nets(DS, DP)
print("== 검증 2024-01~2026-11"); [print(A.line(k, x, "2024-01-01", e)) for k, x in o.items()]
for c, l in ((.004, 1), (.002, 2)): print(f"-- 비용 {c*100:.1f}% · 지연 {l-1}일"); [print(A.line(k, x, "2024-01-01", e)) for k, x in F.nets(DS, DP, c, l).items()]
print("== 앞선 기간 2019-07~2020-12(현물)"); [print(A.line(k, o[k], "2019-07-01", "2020-12-31")) for k in list(o)[:2]]
print("== 해마다"); print(pd.DataFrame({k: {y: round(A.stat(x.net, f"{y}-01-01", f"{y}-12-31")["CAGR"] if y < 2026 else ((1 + x.net[f"{y}-01-01":e]).prod() - 1) * 100) for y in range(2021, 2027)} for k, x in o.items()}).T.to_string())
b = DS.R["BTCUSDT"]; print("비트코인 그냥 보유", {p: {k: round(v, 2) for k, v in A.stat(b, *p).items()} for p in (("2021-01-01", "2023-12-31"), ("2024-01-01", e))})
rng = np.random.default_rng(0)
for k, x in o.items():
    d = x.net["2024-01-01":e].fillna(0).values; n = len(d); z = []
    for _ in range(3000):
        i = (rng.integers(0, n, n // 30 + 1)[:, None] + np.arange(30)).ravel()[:n] % n; z.append(np.prod(1 + d[i]) ** (365.25 / n) - 1)
    print("연수익 90% 구간", k, np.percentile(z, [5, 50, 95]).round(2), "손실 확률", round(np.mean(np.array(z) < 0), 2))
P = pd.DataFrame({k: x.net for k, x in o.items()})["2024-01-01":e]; print("상관\n", P.corr().round(2).to_string())
for D, S, n in ((DS, T.spot(DS), "현물2 추세 + BTC100일선"), (DS, T.spot(DS), "현물3 강한 10개 + BTC100일선"), (DP, T.perp(DP), "2 추세 롱숏, 상위100")):
    W = T.final(D, S[n], n).fillna(0); g = (W.shift() * D.R.fillna(0))["2024-01-01":e]; s = g.sum().sort_values(ascending=False)
    print("== 기여", n, "합계", round(s.sum() * 100), "% 상위5", (s.head(5) * 100).round(1).to_dict(), "하위5", (s.tail(5) * 100).round(1).to_dict(), "상위5 빼면", round(s.iloc[5:].sum() * 100), "| 롱 합", round((g.where(W.shift() > 0)).sum().sum() * 100), "숏 합", round((g.where(W.shift() < 0)).sum().sum() * 100), "| 가장 나쁜 날", {str(k.date()): round(v * 100, 1) for k, v in g.sum(axis=1).nsmallest(4).items()}, "한 종목 최대 비중", round(W.abs().max().max(), 2))
    u = {h: round(A.stat(A.run(D, W).net, *p)["SR"], 2) for h, p in {"2024": ("2024-01-01", "2024-12-31"), "2025": ("2025-01-01", "2025-12-31"), "2026": ("2026-01-01", e)}.items()}; print("   해별 샤프", u)
