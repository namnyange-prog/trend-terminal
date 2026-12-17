"""계산 검증: 정답을 아는 가짜 자료."""
import tempfile, numpy as np, pandas as pd, sys; sys.path.insert(0, "research")
import alt_lib as A
rng = np.random.default_rng(1); t = pd.date_range("2021-01-01", periods=700); p = tempfile.mkdtemp(); rec = []; names = ["BTCUSDT"] + [f"A{i:02d}USDT" for i in range(40)]
for s in names:
    c = 100 * np.exp(np.cumsum(rng.normal(0, .04, 700))); rec += [(s, a, x, x * 1.01, x * .99, x, 2e7) for a, x in zip(t, c)]
d = pd.DataFrame(rec); d = d[~((d[0] == "A05USDT") & (d[1] > "2022-03-01") & (d[1] < "2022-04-01"))]; d.loc[(d[0] == "A05USDT") & (d[1] >= "2022-04-01"), [2, 3, 4, 5]] *= 1000
d = d[~((d[0] == "A06USDT") & (d[1] > "2022-01-01"))]; d.to_parquet(p + "/perp.parquet")
pd.DataFrame([(s, a + pd.Timedelta(hours=h), .0001) for s in names for a in t for h in (0, 8, 16)]).to_parquet(p + "/fund.parquet")
D = A.load("perp", p); ok = lambda n, c: print("OK " if c else "BAD", n)
ok("끊긴 뒤 다시 시작(1000배) 가짜 수익 없음", D.R["A05USDT"].abs().max() < .5 and D.age["A05USDT"]["2022-04-01"] == 1)
W = pd.DataFrame(0., D.C.index, D.C.columns); W["A01USDT"] = 1; x = A.run(D, W, 0)
ok("종목 하나 보유 = 그 종목 수익", abs((1 + x.gross).prod() / (D.C.A01USDT.iloc[-1] / D.C.A01USDT.iloc[0]) - 1) < 1e-9)
ok("롱은 하루 3번 펀딩 지급", abs(x.fund.iloc[100] + .0003) < 1e-9); ok("숏은 받음", A.run(D, -W, 0).fund.iloc[100] > 0)
W2 = W * 0; W2["A06USDT"] = 1; ok("상장폐지 뒤 비중 0", A.run(D, W2)["long"].iloc[-1] == 0)
ok("비용", abs(A.run(D, W, .01).net.sum() - x.net.sum() + .01) < 1e-9)
f = (D.R.shift(-1) > 0).astype(float); ok("미래 정보 신호면 크게 벌어야(1일 뒤 적용 확인)", A.run(D, f.div(f.sum(axis=1), axis=0), 0).gross.mean() > .02)
c_ = (D.R > 0).astype(float); ok("당일 수익은 못 먹음", abs(A.run(D, c_.div(c_.sum(axis=1), axis=0), 0).gross.mean()) < .003)
U = A.universe(D); L, S = A.ls_quint(D, U, A.mom(D, 28)); ok("롱 합 ≤1, 종목 10%", L.sum(axis=1).max() <= 1.0001 and L.max().max() <= .1001)
# 앞을 잘라도 신호가 같은가(미래 참조 검사)
import copy
def cutD(D, n):
    E = copy.copy(D)
    for k in "C R V H L O live age lr adv vol F seg".split(): setattr(E, k, getattr(D, k).iloc[:n])
    return E
E = cutD(D, 500)
for n, fn in {"추세": lambda D: A.S_trend(D, A.universe(D)), "돈치안": lambda D: A.S_trend(D, A.universe(D), donch=True), "모멘텀": lambda D: A.ls_quint(D, A.universe(D), A.mom(D, 28))[0], "변동성맞춤": lambda D: A.voltarget(D, A.S_trend(D, A.universe(D))), "헤지": lambda D: A.hedge(D, A.S_trend(D, A.universe(D)))}.items():
    ok("미래 참조 없음: " + n, np.allclose(fn(D).iloc[:500].fillna(0), fn(E).fillna(0)))
rr = [A.stat(A.run(D, A.S_trend(D, U), 0).gross)["SR"]]; ok(f"무작위 자료에서 추세 샤프 작음 {rr[0]:.2f}", abs(rr[0]) < 1.5)
