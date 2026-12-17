"""전략 후보(개발 전에 정한 목록). 모두 7일 나눠 교체, 변동성 20% 맞춤, 한쪽 비용 0.2%, 선물은 실제 펀딩비 반영."""
import numpy as np, pandas as pd, alt_lib as A
def perp(D):
    U = A.universe(D, 100, 5e6, 60); U30 = A.universe(D, 30, 2e7, 60); b = D.C["BTCUSDT"]; up = A.btc_up(D); S = {}
    Z = pd.DataFrame(0., D.C.index, D.C.columns); B1 = Z.copy(); B1["BTCUSDT"] = 1.
    S["[기준] BTC 추세(롱만)"] = B1.mul(sum((b > b.rolling(n).mean()) * 1. for n in (20, 50, 100, 200)) / 4, axis=0)
    S["[기준] 알트 100개 그냥 보유"] = A.invvol(D, U, .1)
    S["1 추세 롱만, 상위30"] = A.S_trend(D, U30, donch=True); S["1 추세 롱만, 상위100"] = A.S_trend(D, U, donch=True)
    S["1b 추세 롱만 + BTC100일선"] = S["1 추세 롱만, 상위100"].mul(up, axis=0)
    S["2 추세 롱숏, 상위30"] = A.S_trend(D, U30, short=True); S["2 추세 롱숏, 상위100"] = A.S_trend(D, U, short=True)
    m = sum(A.mom(D, n).where(U).rank(axis=1, pct=True) for n in (14, 28, 56)) / 3
    def ls(score, q=.2):
        l, s = A.ls_quint(D, U, score, q); return A.hedge(D, l - s)
    S["3 상대강도 롱숏"] = ls(m)
    S["4 펀딩비 롱숏(낮은 쪽 롱)"] = ls(-D.F.rolling(7).mean())
    S["5 저변동성 롱숏"] = ls(-D.vol)
    S["6 거래대금 급증 반대로"] = ls(-(D.V.rolling(7).mean() / D.V.rolling(60).mean()))
    S["7 5일 반전"] = ls(-A.mom(D, 5))
    new = (D.age >= 14) & (D.age <= 180) & (D.adv.fillna(D.V.rolling(10).median()) > 5e6) & D.live
    first = D.C.apply(lambda x: x.first_valid_index()); new.loc[:, first[first <= "2020-03-01"].index] = False; new["BTCUSDT"] = False
    S["8 새 상장 숏 + BTC 롱"] = A.hedge(D, -A.invvol(D, new, .05))
    al = A.invvol(D, U, .05); S["9 알트 전체 숏 + BTC 롱"] = A.hedge(D, -al)
    return S
TR = {"1 추세 롱만, 상위30": 1, "1 추세 롱만, 상위100": 1, "7 5일 반전": 3}
def spot(D):
    U = A.universe(D, 50, 3e6, 60); up = A.btc_up(D); m = sum(A.mom(D, n).where(U).rank(axis=1, pct=True) for n in (14, 28, 56)) / 3
    t = A.S_trend(D, U, donch=True); pos = A.mom(D, 28) > 0; top = m.where(U & pos).rank(axis=1, ascending=False) <= 10
    return {"현물1 추세 롱만, 상위50": t, "현물2 추세 + BTC100일선": t.mul(up, axis=0), "현물3 강한 10개 + BTC100일선": A.invvol(D, top, .15).mul(up, axis=0)}
def final(D, W, name, cost=.002, tgt=.2): return A.voltarget(D, A.tranche(W, TR.get(name, 7)), tgt, cost=cost)
