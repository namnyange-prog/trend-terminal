"""최종 후보 — 개발 기간(2021~2023) 결과만 보고 확정. 2024년 이후를 열어 본 뒤에는 바꾸지 않음."""
import pandas as pd, alt_lib as A, strats as T
def nets(DS, DP, cost=.002, lag=1):
    s, p = T.spot(DS), T.perp(DP); o = {}
    for k, D, S, n in (("가 추세+BTC필터(현물 롱만)", DS, s, "현물2 추세 + BTC100일선"), ("나 강한10개+BTC필터(현물 롱만)", DS, s, "현물3 강한 10개 + BTC100일선"), ("다 추세 롱숏(선물 100개)", DP, p, "2 추세 롱숏, 상위100"),
                       ("[기준] BTC 추세", DP, p, "[기준] BTC 추세(롱만)"), ("[기준] 알트 100개 보유", DP, p, "[기준] 알트 100개 그냥 보유")):
        o[k] = A.run(D, T.final(D, S[n], n), cost, lag)
    ks = list(o)[:3]; m = pd.concat([o[k].net for k in ks], axis=1).fillna(0).mean(axis=1)
    k = (.2 / (m.rolling(60, min_periods=30).std() * 365 ** .5)).clip(upper=1.5).fillna(0).shift().fillna(0)
    c = sum(o[q] for q in ks).fillna(0) / 3; o["라 세 가지 합침(가+나+다)"] = c.mul(k, axis=0)
    return o
