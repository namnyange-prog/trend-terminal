"""개발 기간(2021~2023)만: 자료를 2023-12-31에서 잘라 검증 기간은 계산도 출력도 하지 않음."""
import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, strats as T
a, b = "2021-01-01", "2023-12-31"; N = {}
for kind, fn in (("perp", T.perp), ("spot", T.spot)):
    D0 = A.load(kind); print(f"== {kind}: 제외한 주식·ETF 연동 {len(D0.tradfi)}개", D0.tradfi)
    q = D0.wkratio; print("경계 근처(주말비 0.25~0.5)", {k: round(v, 2) for k, v in q[(q > .25) & (q < .5)].items()})
    D = A.cutoff(D0, b); U = A.universe(D, 100, 5e6); print("거래 대상 수(연말)", {y: int(U.loc[f"{y}-12-30"].sum()) for y in (2020, 2021, 2022, 2023)})
    for n, W in fn(D).items():
        x = A.run(D, T.final(D, W, n)); N[n] = x.net[a:b]
        print(A.line(n, x, a, b), "| 해마다", [round(A.stat(x.net, f"{y}-01-01", f"{y}-12-31")["CAGR"]) for y in (2021, 2022, 2023)])
print("\n상관"); print(pd.DataFrame(N).corr().round(1).rename(columns=lambda c: c[:6]).to_string())
