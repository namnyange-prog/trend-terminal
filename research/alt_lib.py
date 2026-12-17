"""알트코인 전략 계산 도구. 규칙: 그날 종가까지의 정보로 비중 결정 → 다음 날 수익부터 적용."""
import numpy as np, pandas as pd
STABLE = set("USDC FDUSD TUSD BUSD DAI USDP EUR GBP AEUR USDE XUSD USD1 BFUSD RLUSD PAXG XAUT EURI USDS PYUSD USTC SUSD GUSD TRY BRL AUD U USDT WBTC WBETH BNSOL".split())
EXTRA = set("BTCDOM DEFI BLUEBIRD FOOTBALL USDBRL RWUSD KGST UST".split())      # 지수·통화 연동
def bad(s):
    b = s[:-4]
    return b in STABLE or b in EXTRA or (len(b) > 4 and b.endswith(("UP", "DOWN", "BULL", "BEAR")))

class Data: pass
def load(kind, path="alt_cache"):
    d = pd.read_parquet(f"{path}/{kind}.parquet"); d.columns = list("stohlcv"); d["t"] = d.t.dt.normalize()
    d = d[~d.s.map(bad)].drop_duplicates(["s", "t"], keep="last").sort_values(["s", "t"])
    D = Data(); idx = pd.date_range(d.t.min(), d.t.max())
    W = {k: d.pivot(index="t", columns="s", values=k).reindex(idx) for k in "ohlcv"}
    # 주식·ETF 연동 상품 제거: 2025년 이후 상장, 주말 거래대금이 평일의 35% 미만(코인은 대개 60% 이상)
    we = idx.dayofweek >= 5; V = W["v"]; first = W["c"].apply(lambda x: x.first_valid_index())
    q = V[we].median() / V[~we].median(); D.tradfi = sorted(q.index[(q < .35) & (first >= "2025-01-01")]); D.wkratio = q[first >= "2025-01-01"]
    W = {k: v.drop(columns=D.tradfi) for k, v in W.items()}
    # 다른 종목으로 끊음(가짜 수익 제거): 3일 넘게 비었거나, 거래가 멈췄다 크게 뛴 액면 변경, +900% 초과, 이름을 물려받은 새 코인
    raw = W["c"]; C = raw.ffill(limit=3); R = C.pct_change(fill_method=None)
    stopped = raw.shift().isna() & raw.ffill().shift().notna() & raw.notna()
    cut = (R > 9) | (stopped & C.shift().isna()) | (stopped & ((R < -.8) | (R > 2)))
    if "LITUSDT" in cut: cut.loc[cut.index == "2025-12-23", "LITUSDT"] = True      # 라이텐트리 → 라이터
    R = R.mask(cut); D.seg = cut.cumsum()
    D.C, D.R, D.V, D.H, D.L, D.O = C, R, W["v"].fillna(0), W["h"], W["l"], W["o"]
    D.live = C.notna() & (D.V.rolling(4, min_periods=1).max() > 0)                # 상장폐지 뒤 거래 0인 빈 봉 제외
    seglen = pd.DataFrame({s: D.live[s].groupby(D.seg[s]).cumsum() for s in C}); D.age = seglen.where(D.live)
    D.lr = np.log1p(R.clip(lower=-.9999)).fillna(0)
    D.adv = D.V.rolling(30, min_periods=20).median()
    D.vol = R.rolling(30, min_periods=20).std() * 365 ** .5
    D.F = pd.DataFrame(0.0, index=idx, columns=C.columns)
    if kind == "perp":
        f = pd.read_parquet(f"{path}/fund.parquet"); f.columns = ["s", "t", "r"]
        # 00:00(UTC) 정산분은 전날 보유자가 냄 → 1초 빼서 전날에 붙임
        f["t"] = (f.t - pd.Timedelta(minutes=5)).dt.normalize()
        D.F = f[f.s.isin(C.columns)].pivot_table(index="t", columns="s", values="r", aggfunc="sum").reindex(index=idx, columns=C.columns).fillna(0)
    return D

def cutoff(D, b):
    """b일까지만 남김(검증 기간을 개발 단계에서 못 보게)."""
    E = Data()
    for k, v in vars(D).items(): setattr(E, k, v.loc[:b] if isinstance(v, pd.DataFrame) and isinstance(v.index, pd.DatetimeIndex) else v)
    return E
def mom(D, n):
    """n일 수익(로그). 끊긴 뒤 n일이 안 찼으면 없음."""
    return D.lr.rolling(n).sum().where(D.age > n)
def universe(D, top=100, min_adv=5e6, min_age=60, btc=False):
    a = D.adv.where((D.age >= min_age) & (D.adv >= min_adv) & D.live)
    if not btc: a = a.assign(BTCUSDT=np.nan)
    return a.rank(axis=1, ascending=False) <= top
def tranche(W, k=7):
    """k일 주기 교체를 매일 1/k씩 나눠 실행(교체 요일 운을 없앰)."""
    return W.rolling(k, min_periods=1).mean() if k > 1 else W
def invvol(D, m, cap):
    w = (1 / D.vol.clip(lower=.3)).where(m, 0).fillna(0); w = w.div(w.sum(axis=1).replace(0, np.nan), axis=0).fillna(0)
    return w.clip(upper=cap)
def run(D, W, cost=.002, lag=1, stop=None):
    w = W.reindex(columns=D.C.columns).fillna(0).where(D.live, 0).shift(lag).fillna(0)
    r = D.R.fillna(0); g = (w * r).sum(axis=1); fund = -(w * D.F).sum(axis=1)
    to = (w - w.shift().fillna(0)).abs().sum(axis=1)
    return pd.DataFrame({"net": g + fund - to * cost, "gross": g, "fund": fund, "to": to, "long": w.clip(lower=0).sum(axis=1), "short": -w.clip(upper=0).sum(axis=1)})
def voltarget(D, W, tgt=.20, cap=1.5, gcap=2.0, cost=.002):
    """전체 변동성 맞춤: 어제까지의 실현 변동성(60일)으로 크기 조절, 총 노출 gcap 이하."""
    r = run(D, W, cost)["net"]; v = r.rolling(60, min_periods=30).std() * 365 ** .5
    k = (tgt / v).clip(upper=cap).fillna(0); X = W.mul(k, axis=0); g = X.abs().sum(axis=1)
    return X.mul((gcap / g).clip(upper=1).fillna(0), axis=0)
def stat(r, a=None, b=None):
    r = r[a:b]; e = (1 + r).cumprod(); y = len(r) / 365.25; e0 = np.r_[1, e.values]
    return dict(CAGR=100 * (max(e.iloc[-1], 1e-9) ** (1 / y) - 1), MDD=100 * (e0 / np.maximum.accumulate(e0) - 1).min(), SR=r.mean() / r.std() * 365 ** .5 if r.std() > 0 else 0)
def line(n, x, a, b):
    s = stat(x["net"], a, b); y = x[a:b]
    return f"{n:34s} 연 {s['CAGR']:7.1f}%  낙폭 {s['MDD']:6.1f}%  샤프 {s['SR']:5.2f} | 연회전 {y.to.mean()*365:6.1f} 펀딩 {y.fund.mean()*36500:6.1f}% 롱 {y.long.mean():.2f} 숏 {y.short.mean():.2f}"

# ───────── 전략 조각(신호는 모두 종가 판단) ─────────
LOOK = (10, 20, 40, 80)
def ls_quint(D, U, score, q=.2, cap=.1):
    r = score.where(U).rank(axis=1, pct=True); return invvol(D, r > 1 - q, cap), invvol(D, r <= q, cap)
def S_trend(D, U, short=False, cap=.1, donch=False):
    """종목마다 추세 신호(여러 기간 평균) × 변동성 역수. 롱만이면 안 오르는 만큼 현금."""
    if donch:
        sg = 0
        for n in LOOK:
            hi, lo = D.C.rolling(n).max(), D.C.rolling(n).min(); x = pd.DataFrame(np.nan, D.C.index, D.C.columns)
            x = x.mask(D.C >= hi, 1.0).mask(D.C <= (hi + lo) / 2, 0.0); sg = sg + x.ffill().where(D.age > n, 0)
        sg = sg / len(LOOK)
    else:
        sg = sum(np.sign(mom(D, n)).fillna(0) for n in LOOK) / len(LOOK)
    sg = sg if short else sg.clip(lower=0)
    return (invvol(D, U, cap) * sg).fillna(0)
def btc_up(D, n=100):
    b = D.C["BTCUSDT"]; return (b > b.rolling(n).mean()).astype(float)
def hedge(D, W, target=0.0, n=60):
    """BTC로 베타 중립."""
    b = D.R["BTCUSDT"]; mb = b.rolling(n, min_periods=30).var()
    beta = D.R.rolling(n, min_periods=30).cov(b).div(mb, axis=0).clip(0, 3).fillna(1)
    X = W.copy(); X["BTCUSDT"] = X.get("BTCUSDT", 0) - ((W * beta).sum(axis=1) - target); return X
