"""부트스트랩(정상 블록, 자산 함께 뽑기) + 걷기 앞으로 선택 + 성과 차이의 유의성."""
import sys
from lab import *
from run1 import C
pd.set_option("display.width", 250)

PICK = ["현재: KR70 NDX15 MSTR15", "KR70 NDX30(MSTR 빼기)", "KR70 NDX15 TQQQ15(200선)", "KR70 NDX15 MSTR7.5 TQQQ7.5",
        "KR70 NDX15 SOXL15(200선)", "KR70 NDX15 MSTR7.5 SOXL7.5", "KR70 NDX10 MSTR10 TQQQ5 SOXL5"]
idx = pd.bdate_range("2001-01-02", "2026-12-17")


def lvl(s):
    return s.reindex(s.index.union(idx)).ffill().reindex(idx)


cols = {"KR": DATA["kr"]["kr2000"], "CASH": DATA["cash"], "NDX": DATA["ndx_krw"]}
for k in ("MSTR", "TQQQ", "SOXL"):
    cols["k_" + k] = DATA["krw"][k]
for k in ("QQQ", "SOXX", "MSTR"):
    cols["u_" + k] = DATA["usd"][k]
LV = pd.DataFrame({k: lvl(v) for k, v in cols.items()}).dropna()
RET = LV.pct_change().fillna(0.0).values
NAMES = list(LV.columns)


def boot_data(rng, n, mean_block):
    """정상 부트스트랩: 블록 길이 ~ 기하분포(평균 mean_block)."""
    T = RET.shape[0]
    out = np.empty(n, dtype=int)
    i = rng.integers(T)
    for t in range(n):
        if t > 0 and rng.random() < 1 / mean_block:
            i = rng.integers(T)
        else:
            i = (i + 1) % T
        out[t] = i
    r = RET[out]
    di = pd.bdate_range("2000-01-03", periods=n)
    L = pd.DataFrame(np.cumprod(1 + r, axis=0), index=di, columns=NAMES)
    d = {"fx": DATA["fx"], "cash": L["CASH"], "ndx_krw": L["NDX"], "kr": {"kr2000": L["KR"]},
         "krw": {k: L["k_" + k] for k in ("MSTR", "TQQQ", "SOXL")},
         "usd": {"QQQ": L["u_QQQ"], "SOXX": L["u_SOXX"], "MSTR": L["u_MSTR"]}}
    return d, di


def bootstrap(n_paths=600, years=10, mean_block=126, seed=7):
    rng = np.random.default_rng(seed)
    n = 252 * (years + 1)                       # 첫 1년은 200일선 준비
    res = {nm: [] for nm in PICK}
    for p in range(n_paths):
        d, di = boot_data(rng, n, mean_block)
        st = str(di[252].date())
        for nm in PICK:
            w, r = C[nm]
            e = simulate(w, r, st, str(di[-1].date()), data=d)["eq"]
            m = metrics(e)
            res[nm].append((m["cagr"], m["mdd"], m["sharpe"]))
    return {k: np.array(v) for k, v in res.items()}


if __name__ == "__main__":
    for mb in (63, 252):
        R = bootstrap(n_paths=int(sys.argv[1]) if len(sys.argv) > 1 else 400, mean_block=mb)
        base = R[PICK[0]]
        rows = []
        for nm in PICK:
            a = R[nm]
            rows.append({"name": nm, "CAGR 중앙": np.median(a[:, 0]), "CAGR 5%": np.percentile(a[:, 0], 5), "CAGR 95%": np.percentile(a[:, 0], 95),
                         "MDD 중앙": np.median(a[:, 1]), "MDD 나쁜 5%": np.percentile(a[:, 1], 5), "샤프 중앙": np.median(a[:, 2]),
                         "지금보다 CAGR↑ 확률": (a[:, 0] > base[:, 0]).mean() * 100, "지금보다 MDD 얕을 확률": (a[:, 1] > base[:, 1]).mean() * 100,
                         "평균 CAGR 차이": (a[:, 0] - base[:, 0]).mean()})
        print(f"\n### 부트스트랩 10년 경로 {len(base)}개, 평균 블록 {mb}일 (2001~2026 일별 수익을 자산 함께 뽑음)")
        print(pd.DataFrame(rows).set_index("name").round(2).to_string())
