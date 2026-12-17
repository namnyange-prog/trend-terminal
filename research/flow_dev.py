"""개발: 2022-02~2024-06만. 선택 규칙(미리 정함): ①방향은 개발 기간 비용 전 성과로 ②비용 뒤 샤프>0.5 ③개발 기간 앞·뒤 절반 모두 이익 ④교체 3·7일 모두 이익."""
import sys; sys.path.insert(0, "research")
import numpy as np, pandas as pd, alt_lib as A, flow as F
D0 = F.load(); a, mid, b = "2022-02-01", "2023-04-15", "2024-06-30"; D = A.cutoff(D0, b); print("== 개발", a, b, "현물 짝 있는 선물", D.spotmap)
U = A.universe(D, 100, 5e6, 60); X = F.feats(D); print("자료 있는 비율(대상 중)", {k: round(float((x.notna() & U)[a:b].sum().sum() / U[a:b].sum().sum()), 2) for k, x in X.items()})
N = F.neutral(D, X, U); Y = F.rk(F.target(D), U); sg = {}; keep = []
print(f"{'신호':16s} IC평균  t값 | 방향 | 7일: 비용전 샤프, 비용뒤 샤프/연/낙폭, 앞·뒤 절반 | 3일 | 1일 | 비용0.1%(7일)")
for k, s in N.items():
    ic = s.corrwith(Y, axis=1, method="spearman")[a:"2024-06-22"]; t = ic[::7].mean() / ic[::7].std() * ic[::7].count() ** .5
    g = A.stat(A.run(D, F.book(D, s), 0).net, a, b)["SR"]; d = 1 if g >= 0 else -1; sg[k] = d; r = {h: A.run(D, F.book(D, s * d, h)) for h in (7, 3, 1)}; st = {h: A.stat(x.net, a, b) for h, x in r.items()}
    h1, h2 = A.stat(r[7].net, a, mid)["SR"], A.stat(r[7].net, mid, b)["SR"]; ok = st[7]["SR"] > .5 and min(h1, h2) > 0 and min(st[3]["CAGR"], st[7]["CAGR"]) > 0; keep += [k] * int(ok)
    print(f"{k:16s} {ic.mean():+.3f} {t:+5.1f} | {d:+d} | {abs(g):.2f}, {st[7]['SR']:.2f}/{st[7]['CAGR']:.0f}%/{st[7]['MDD']:.0f}%, {h1:.2f}·{h2:.2f} | {st[3]['SR']:.2f} | {st[1]['SR']:.2f} | {A.stat(A.run(D, F.book(D, s * d), .001).net, a, b)['SR']:.2f} | 회전 {r[7].to[a:b].mean()*365:.0f} {'← 통과' if ok else ''}")
print("== 통과", {k: sg[k] for k in keep}); print("방향 전체", sg)
if keep:
    c = sum(N[k].fillna(0) * sg[k] for k in keep).where(U); print(A.line("통과 신호 합침 7일", A.run(D, F.book(D, c)), a, b)); print(A.line("통과 신호 합침 3일", A.run(D, F.book(D, c, 3)), a, b))
P, co = F.ml(D, N, U); r = A.run(D, F.book(D, P)); print(A.line("학습 모형(매달 재학습) 2023-01~", r, "2023-01-15", b)); print(co.iloc[[0, -1]].T.round(4).to_string())
print("== 시장 방향 판단(알트 바구니 롱/숏)"); al = A.invvol(D, U, .05)
for n, x in {"일반 롱숏비": np.log(D.m_glob_m.where(U)).median(axis=1), "펀딩비": D.F.where(U).median(axis=1).rolling(3).mean(), "미결제약정 증가": X["미결제약정 7일 증가"].where(U).median(axis=1)}.items():
    z = ((x - x.rolling(90, min_periods=45).mean()) / x.rolling(90, min_periods=45).std()).clip(-2, 2) / 2
    for d in (1, -1): print(A.line(f"{n} {'따라가기' if d > 0 else '반대로'}", A.run(D, A.voltarget(D, A.tranche(al.mul(z * d, axis=0).fillna(0), 3))), a, b))
