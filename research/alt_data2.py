"""바이낸스 거래자 행동 자료: 시장가 매수 비중·거래 수(현물/선물), 선물 프리미엄, 롱숏 비율·미결제약정(5분 → 하루 요약)."""
import sys, time, concurrent.futures as cf; sys.path.insert(0, "research")
from pathlib import Path
import numpy as np, pandas as pd
mode = sys.argv[1]
if mode == "merge":
    d = pd.concat([pd.read_parquet(p) for p in sorted(Path(".").glob("met_*.parquet"))]); Path("alt_met").mkdir(exist_ok=True); d.to_parquet("alt_met/met.parquet")
    print("== 합침", d.shape, "종목", d.s.nunique(), d.t.min(), d.t.max()); print("연도별 종목-일", d.groupby(d.t.str[:4]).size().to_dict())
    print("빈 값 비율", d.isna().mean().round(3).to_dict()); print("하루 5분봉 수", d.n.describe().round(0).to_dict()); print(d.drop(columns=["s", "t"]).describe(percentiles=[.01, .5, .99]).round(3).to_string()); sys.exit()
import alt_data as G      # 같은 내려받기 함수(저장된 파일은 다시 받지 않음)
if mode == "base":
    x = lambda r: (float(r[0]), float(r[7]), float(r[8]), float(r[10]))
    G.grab("spotx", "data/spot/monthly/klines/", "1d/", x); G.grab("perpx", "data/futures/um/monthly/klines/", "1d/", x)
    G.grab("prem", "data/futures/um/monthly/premiumIndexKlines/", "1d/", lambda r: (float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])))
    import alt_lib as A
    D = A.load("perp"); rk = D.adv.where(D.live & (D.age >= 20)).rank(axis=1, ascending=False)
    need = (rk <= 130).astype(float); need["BTCUSDT"] = 1.; need = need[::-1].rolling(40, min_periods=1).max()[::-1] > 0     # 대상에 들기 40일 전부터(특징 계산용)
    need = need & D.C.notna(); q = need.loc["2021-12-01":].stack(); q = q[q].reset_index().iloc[:, :2]; q.columns = ["t", "s"]; q["t"] = q.t.dt.strftime("%Y-%m-%d")
    q.to_parquet("todo.parquet"); print("받을 종목-일", len(q), "종목", q.s.nunique())
if mode == "metrics":
    k, n = int(sys.argv[2]), int(sys.argv[3]); q = pd.read_parquet("todo.parquet").iloc[k::n]; T0 = time.time()
    def one(a):
        t, s = a; r = None
        import io, zipfile
        g = G.get(f"{G.BASE}data/futures/um/daily/metrics/{s}/{s}-metrics-{t}.zip")
        if g is None: return None
        try:
            z = zipfile.ZipFile(io.BytesIO(g.content)); d = pd.read_csv(z.open(z.namelist()[0]))
        except Exception: return None
        d = d.sort_values("create_time").iloc[:, 2:8].apply(pd.to_numeric, errors="coerce").replace(0, np.nan); d.columns = ["oi", "oiv", "topacc", "toppos", "glob", "taker"]
        l = d.ffill().iloc[-1] if len(d) else None
        return None if l is None else dict(t=t, s=s, n=len(d), **{c: l[c] for c in d}, **{c + "_m": np.exp(np.log(d[c]).mean()) for c in ("topacc", "toppos", "glob", "taker")})
    out = []
    with cf.ThreadPoolExecutor(32) as ex:
        for i, r in enumerate(ex.map(one, q.itertuples(index=False, name=None), chunksize=1)):
            if r: out.append(r)
            if i % 5000 == 0: print(i, len(q), len(out), "실패", G.FAIL[0], round(time.time() - T0), flush=True)
    pd.DataFrame(out).to_parquet(f"met_{k}.parquet"); print("끝", len(q), len(out), "실패", G.FAIL[0])
