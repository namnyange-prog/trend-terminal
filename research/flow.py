"""거래자 행동 신호(추세 아님). 모든 신호는 최근 7·28일 수익률, 변동성, 거래대금의 영향을 매일 횡단면 회귀로 제거한 나머지만 씀."""
import re, numpy as np, pandas as pd, alt_lib as A
base = lambda s: re.sub(r"^(1000000|1000|1M)(?=[A-Z])", "", s)
def load():
    D = A.load("perp"); idx, col = D.C.index, D.C.columns
    m = pd.read_parquet("alt_met/met.parquet"); m["t"] = pd.to_datetime(m.t); m = m[m.s.isin(col)]
    pv = lambda d, v: d.pivot_table(index="t", columns="s", values=v, aggfunc="last").reindex(index=idx, columns=col)
    for c in ("oi", "oiv", "topacc_m", "toppos_m", "glob_m"): setattr(D, "m_" + c, pv(m, c).ffill(limit=2))
    def ext(n):
        d = pd.read_parquet(f"alt_cache/{n}.parquet"); d.columns = ["s", "t", "v", "n", "tb"]; d["t"] = d.t.dt.normalize(); return d
    p = ext("perpx"); p = p[p.s.isin(col)]; D.pv, D.pn, D.ptb = (pv(p, c) for c in ("v", "n", "tb"))
    s = ext("spotx"); mp = {}
    have = set(s.s)
    for c in col:
        if c in have: mp[c] = c
        elif base(c) in have: mp[c] = base(c)
    W = {k: s.pivot_table(index="t", columns="s", values=k, aggfunc="last").reindex(idx) for k in ("v", "tb")}
    D.sv, D.stb = (pd.DataFrame({c: W[k][mp[c]] for c in mp}).reindex(columns=col) for k in ("v", "tb"))
    q = pd.read_parquet("alt_cache/prem.parquet"); q.columns = ["s", "t", "o", "h", "l", "c"]; q["t"] = q.t.dt.normalize(); q["a"] = (q.o + q.c) / 2
    D.prem = pv(q[q.s.isin(col)], "a"); D.spotmap = len(mp); return D
def feats(D):
    L = lambda x: np.log(x.where(x > 0)); M = lambda x, n: x.rolling(n, min_periods=max(2, n * 2 // 3)).mean(); S = lambda x, n: x.rolling(n, min_periods=max(1, n * 2 // 3)).sum()
    chg = lambda x: M(x, 7) - M(x, 28).shift(7); g, tp = L(D.m_glob_m), L(D.m_toppos_m); im = lambda tb, v, n: 2 * S(tb, n) / S(v, n).replace(0, np.nan) - 1
    sz = L(D.pv / D.pn.replace(0, np.nan)); sh = L(S(D.sv, 7)) - L(S(D.pv, 7)); sh28 = L(S(D.sv, 28)) - L(S(D.pv, 28)); oi = L(D.m_oi)
    return {"일반 롱숏비 수준": M(g, 7), "일반 롱숏비 변화": chg(g), "상위 트레이더 수준": M(tp, 7), "상위-일반 차이": M(tp - g, 7), "상위-일반 차이 변화": chg(tp - g),
            "미결제약정 7일 증가": oi - oi.shift(7), "미결제약정/거래대금": L(D.m_oiv) - L(D.adv), "선물 시장가매수 7일": im(D.ptb, D.pv, 7), "선물 시장가매수 1일": im(D.ptb, D.pv, 1),
            "현물 시장가매수 7일": im(D.stb, D.sv, 7), "현물-선물 매수 차이": im(D.stb, D.sv, 7) - im(D.ptb, D.pv, 7), "현물 거래 비중": sh, "현물 거래 비중 변화": sh - sh28.shift(7),
            "프리미엄 7일": M(D.prem, 7), "펀딩비 7일": M(D.F.where(D.live), 7), "거래당 금액 변화": chg(sz)}
def rk(x, U): return x.where(U).rank(axis=1, pct=True) - .5
def neutral(D, X, U):
    """날마다 순위를 [7일 수익, 28일 수익, 변동성, 거래대금] 순위에 회귀한 나머지."""
    Z = [rk(z, U).fillna(0).values for z in (A.mom(D, 7), A.mom(D, 28), D.vol, D.adv)]; o = {}
    for k, x in X.items():
        y = rk(x, U).values; r = np.full(y.shape, np.nan)
        for i in range(len(y)):
            j = ~np.isnan(y[i])
            if j.sum() < 25: continue
            B = np.column_stack([np.ones(j.sum())] + [z[i, j] for z in Z]); r[i, j] = y[i, j] - B @ np.linalg.lstsq(B, y[i, j], rcond=None)[0]
        o[k] = pd.DataFrame(r, x.index, x.columns)
    return o
def book(D, score, h=7, q=.2, cost=.002):
    r = score.rank(axis=1, pct=True); w = A.invvol(D, r > 1 - q, .1) - A.invvol(D, r <= q, .1)
    return A.voltarget(D, A.hedge(D, A.tranche(w, h)), cost=cost)
def target(D, h=7):
    """t+1~t+h 비트코인 베타를 뺀 수익(횡단면 순위). 학습용."""
    b = D.R["BTCUSDT"]; beta = D.R.rolling(60, min_periods=30).cov(b).div(b.rolling(60, min_periods=30).var(), axis=0).clip(0, 3)
    f = D.lr.rolling(h).sum().shift(-h); return f.sub(beta.mul(f["BTCUSDT"], axis=0)).where(D.live.shift(-h, fill_value=False) | D.live)
def ml(D, N, U, h=7, start="2023-01-01"):
    """매달 그때까지의 자료로만 다시 학습(마지막 h+1일은 정답을 아직 모르니 뺌). 릿지 + 부스팅 평균."""
    from sklearn.linear_model import Ridge; from sklearn.ensemble import HistGradientBoostingRegressor as G
    ks = list(N); X = np.stack([N[k].fillna(0).values for k in ks], -1); ok = U.values & (np.sum([N[k].notna().values for k in ks], 0) >= 10); y = rk(target(D, h), U).values
    idx = D.C.index; P = np.full(ok.shape, np.nan); co = {}
    for m in pd.date_range(start, idx[-1], freq="MS"):
        i0 = idx.get_loc(m); tr = np.zeros(len(idx), bool); tr[max(0, idx.get_loc("2022-02-01")):i0 - h - 1] = True
        a = ok & tr[:, None] & ~np.isnan(y); te = ok & ((idx >= m) & (idx < m + pd.offsets.MonthBegin(1)))[:, None]
        if not te.any(): continue
        r = Ridge(1000).fit(X[a], y[a]); g = G(max_depth=3, max_iter=150, learning_rate=.03, min_samples_leaf=2000, l2_regularization=50, random_state=0).fit(X[a], y[a])
        p1, p2 = r.predict(X[te]), g.predict(X[te]); P[te] = p1 / r.predict(X[a]).std() + p2 / g.predict(X[a]).std(); co[m] = r.coef_
    return pd.DataFrame(P, idx, D.C.columns), pd.DataFrame(co, ks).T
def book2(D, score, U, h=7, qi=.2, qo=.45, cost=.002):
    """교체 줄이기: 상·하위 20%에 들면 사고, 45% 밖으로 나가야 정리."""
    r = score.rank(axis=1, pct=True).where(U); R_ = r.values; L = np.zeros(R_.shape, bool); S = L.copy()
    for i in range(1, len(R_)):
        x = R_[i]; L[i] = (x > 1 - qi) | (L[i - 1] & (x > 1 - qo)); S[i] = (x <= qi) | (S[i - 1] & (x <= qo))
    f = lambda m: A.invvol(D, pd.DataFrame(m, r.index, r.columns), .1)
    return A.voltarget(D, A.hedge(D, A.tranche(f(L) - f(S), h)), cost=cost)
def crowd(D, U, win=90, h=3, neu=False):
    """시장 방향: 일반 계정 롱숏비(대상 코인 중앙값)가 평소보다 높으면 알트 바구니 숏, 낮으면 롱. neu=True면 바구니 추세의 영향을 과거 자료로만 회귀해 뺌."""
    x = np.log(D.m_glob_m.where(U)).median(axis=1).ffill(limit=3); z = (x - x.rolling(win, min_periods=win // 2).mean()) / x.rolling(win, min_periods=win // 2).std()
    al = A.invvol(D, U, .05)
    if neu:
        c = np.log1p((al.shift() * D.R.fillna(0)).sum(axis=1)).cumsum(); P = [((c - c.shift(n)) / (c.diff().rolling(60, min_periods=30).std() * n ** .5)) for n in (7, 28, 84)]
        Q = pd.concat(P, axis=1); y = z.copy() * np.nan; V = Q.values; Z = z.values
        for i in range(200, len(z)):
            j = slice(max(0, i - 365), i); ok = ~np.isnan(Z[j]) & ~np.isnan(V[j]).any(axis=1)
            if ok.sum() > 120 and not np.isnan(V[i]).any():
                B = np.linalg.lstsq(np.column_stack([np.ones(ok.sum()), V[j][ok]]), Z[j][ok], rcond=None)[0]; y.iloc[i] = Z[i] - B[0] - V[i] @ B[1:]
        z = y
    return A.voltarget(D, A.tranche(al.mul(-z.clip(-2, 2) / 2, axis=0).fillna(0), h))
def basket_trend(D, U):
    al = A.invvol(D, U, .05); c = np.log1p((al.shift() * D.R.fillna(0)).sum(axis=1)).cumsum(); s = sum(np.sign(c - c.shift(n)) for n in (7, 14, 28, 56)) / 4
    return A.voltarget(D, A.tranche(al.mul(s, axis=0).fillna(0), 3))
