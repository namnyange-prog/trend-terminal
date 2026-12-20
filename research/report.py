"""지금 돌고 있는 전략(한국 돌파 70 · 나스닥100 ETF 15 · MSTR 15) 백테스트 그래프와 몬테카를로 시뮬레이션.

자료: research/fetch_dumps.py로 받은 Actions 덤프(research/data/, 공개 저장소에 올리지 않음).
  · 한국 돌파 몫 = tools/live.py의 KEY 그대로, 2014-01-02~2026-12-08, 상장폐지 종목 포함(kr2014a), 수수료·세금·슬리피지 반영된 일별 자산
  · 나스닥100 ETF(133690, 상장 전은 QQQ×환율−보수) · MSTR(원화 환산 200일선·출렁임 90% 규칙, 편도 0.4% 비용, 이익 22% 세금 근사)
  · 몫 사이는 매월 첫 거래일 리밸런싱(실행기와 같음) — 계산은 research/lab.py의 simulate
몬테카를로:
  A) 정상 블록 부트스트랩: 2014~2026 일별 수익(한국 몫·나스닥·MSTR·단기채를 같은 날짜로 함께) 평균 63일 블록으로 이어 붙여
     10년 경로 N개 → 같은 규칙(200일선·리밸런싱)으로 다시 모의 → CAGR·MDD 분포, 큰 낙폭·원금 손실 확률
  B) 순서 섞기: 실제 2014~2026 포트폴리오 일별 수익을 21일 묶음으로 순서만 섞어 N번 → 같은 총수익에서 낙폭이 얼마나 나빠질 수 있는지
  C) 거래 재표본: 한국 돌파 몫의 실제 거래 634건 수익을 무작위로 다시 뽑아 같은 건수로 → 거래 단위 기대값·연속 손실

사용: python research/report.py [출력 폴더] [경로 수=5000]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import DATA, KR, KEY, metrics, simulate  # noqa: E402

import matplotlib  # noqa: E402
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "research/out")
N = int(sys.argv[2]) if len(sys.argv) > 2 else 5000
OUT.mkdir(parents=True, exist_ok=True)
START, END = "2014-01-02", "2026-12-08"
W = {"KR": .70, "NDX": .15, "MSTR": .15}
RULES = {"MSTR": {"ma": 200, "vol_tgt": 0.9, "vol_n": 60, "sig": "krw"}}
TAX = 0.22

# ── 그림 모양(검증된 기본 팔레트, 밝은 바탕) ──
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"


def set_font():
    cands = [os.environ.get("TT_FONT", "")]
    try:
        import koreanize_matplotlib as _k  # noqa: F401
    except Exception:  # noqa: BLE001
        pass
    for root in [Path(sys.prefix) / "lib"]:
        cands += [str(p) for p in root.rglob("NanumGothic.ttf")]
    cands += ["C:/Windows/Fonts/malgun.ttf", "/System/Library/Fonts/AppleSDGothicNeo.ttc", "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"]
    for c in cands:
        if c and Path(c).exists():
            font_manager.fontManager.addfont(c)
            b = Path(c).with_name(Path(c).stem + "Bold" + Path(c).suffix)   # 굵은 글꼴이 옆에 있으면 함께(제목용)
            if b.exists():
                font_manager.fontManager.addfont(str(b))
            plt.rcParams["font.family"] = font_manager.FontProperties(fname=c).get_name()
            break
    plt.rcParams.update({"axes.unicode_minus": False, "axes.edgecolor": GRID, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
                         "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8, "axes.spines.top": False, "axes.spines.right": False,
                         "figure.dpi": 150, "savefig.bbox": "tight", "font.size": 10, "axes.titlesize": 13, "axes.titleweight": "bold",
                         "axes.titlecolor": INK, "axes.titlelocation": "left"})


def note(fig, text):
    fig.text(0.01, -0.02, text, fontsize=8, color=INK2, ha="left", va="top", wrap=True)


def won_axis(ax):
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))


# ─────────────────────────── 백테스트 ───────────────────────────
def backtest():
    port = simulate(W, RULES, START, END, kr_nm="kr2014a", tax=TAX)
    kr = simulate({"KR": 1.0}, {}, START, END, kr_nm="kr2014a")
    e, ek = port["eq"], kr["eq"]
    bm = pd.Series({pd.Timestamp(d + "-01") + pd.offsets.MonthEnd(0): v for d, v in KR["kr2014a"]["bench_monthly"]}).sort_index()
    bm = bm[bm.index <= pd.Timestamp(END) + pd.offsets.MonthEnd(0)]
    first = e.index[0]
    bmn = pd.concat([pd.Series({first: 1e8}), bm]).sort_index() / 1e8          # 덤프의 코스피 월말 값은 모의 시작일 1억 원 기준
    m, mk = metrics(e, DATA["cash"]), metrics(ek, DATA["cash"])
    yrs = (bm.index[-1] - first).days / 365.25
    mb = {"cagr": ((bmn.iloc[-1]) ** (1 / yrs) - 1) * 100, "mdd": float((bmn / bmn.cummax() - 1).min() * 100)}
    det = KR["kr2014a"]["details"][KEY]

    # 1) 자산 곡선(1억 원 시작, 로그 눈금)
    set_font()
    fig, ax = plt.subplots(figsize=(10, 5.2))
    ends = []
    for s, c, lab in ((e * 1e8, BLUE, f"지금 전략(70·15·15) 연 {m['cagr']:.1f}%"), (ek * 1e8, ORANGE, f"한국 돌파 몫만 연 {mk['cagr']:.1f}%"),
                      (bmn * 1e8, AQUA, f"코스피(배당 제외) 연 {mb['cagr']:.1f}%")):
        ax.plot(s.index, s.values / 1e4, color=c, lw=2 if c == BLUE else 1.6, label=lab, solid_capstyle="round")
        ends.append((s.iloc[-1], s.index[-1]))
    for k, (v, t) in enumerate(ends):                          # 끝 값 글자가 겹치지 않게 위아래로 벌림
        dy = 0
        if k < 2 and abs(np.log(ends[0][0] / ends[1][0])) < 0.15:
            dy = 7 if v >= max(ends[0][0], ends[1][0]) else -7
        ax.annotate(f"{v / 1e8:,.1f}억", (t, v / 1e4), xytext=(6, dy), textcoords="offset points", color=INK, fontsize=9, va="center")
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v / 1e4:,.0f}억" if v >= 1e4 else f"{v:,.0f}만"))
    ax.set_title(f"백테스트 자산 곡선 · 1억 원 시작 · {START[:4]}-01 ~ {END}")
    ax.legend(loc="upper left", frameon=False)
    ax.set_ylabel("평가액(로그 눈금)")
    note(fig, "한국 몫: tools/live.py 규칙 그대로, 상장폐지 종목 포함, 수수료·세금·슬리피지 반영. MSTR 몫: 원화 200일선·출렁임 90% 규칙, 편도 0.4%, 이익 22% 세금 근사. "
              "몫 사이 매월 첫 거래일 리밸런싱. 과거 성과는 미래를 보장하지 않으며, 같은 기간으로 규칙을 골랐기 때문에 실제보다 좋게 나왔을 수 있음.")
    fig.savefig(OUT / "1_backtest_equity.png")
    plt.close(fig)

    # 2) 낙폭
    dd = e / e.cummax() - 1
    ddk = ek / ek.cummax() - 1
    fig, ax = plt.subplots(figsize=(10, 3.8))
    ax.fill_between(dd.index, dd.values * 100, 0, color=BLUE, alpha=0.25, lw=0)
    ax.plot(dd.index, dd.values * 100, color=BLUE, lw=1.4, label=f"지금 전략 · 최대 {m['mdd']:.1f}%")
    ax.plot(ddk.index, ddk.values * 100, color=ORANGE, lw=1.0, label=f"한국 돌파 몫만 · 최대 {mk['mdd']:.1f}%")
    i = dd.idxmin()
    ax.annotate(f"{dd.min() * 100:.1f}%\n{i:%Y-%m}", (i, dd.min() * 100), xytext=(8, -4), textcoords="offset points", fontsize=9, color=INK)
    ax.set_title("고점 대비 낙폭")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax.legend(loc="lower left", frameon=False)
    fig.savefig(OUT / "2_backtest_drawdown.png")
    plt.close(fig)

    # 3) 연도별 수익
    y = e.resample("YE").last()
    yr = y.pct_change()
    yr.iloc[0] = y.iloc[0] / e.iloc[0] - 1
    by = pd.Series(KR["kr2014a"]["bench_yearly"]).astype(float) / 100
    years = [d.year for d in yr.index]
    fig, ax = plt.subplots(figsize=(10, 4.2))
    x = np.arange(len(years))
    ax.bar(x - 0.2, yr.values * 100, 0.38, color=BLUE, label="지금 전략", edgecolor="white", linewidth=1)
    ax.bar(x + 0.2, [by.get(str(v), np.nan) * 100 for v in years], 0.38, color=AQUA, label="코스피", edgecolor="white", linewidth=1)
    for xi, v in zip(x, yr.values):
        ax.annotate(f"{v * 100:+.0f}", (xi - 0.2, v * 100), xytext=(0, 3 if v >= 0 else -11), textcoords="offset points", ha="center", fontsize=8, color=INK)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_xticks(x, [str(v) + ("*" if v == 2026 else "") for v in years])
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax.set_title("연도별 수익률")
    ax.legend(loc="upper left", frameon=False)
    note(fig, "* 2026년은 12월 8일까지.")
    fig.savefig(OUT / "3_backtest_yearly.png")
    plt.close(fig)

    r = e.pct_change().dropna()
    mo = e.resample("ME").last().pct_change().dropna()
    out = {"period": [START, END], "portfolio": {k: round(float(v), 2) for k, v in m.items()}, "kr_only": {k: round(float(v), 2) for k, v in mk.items()},
           "kospi": {k: round(float(v), 2) for k, v in mb.items()}, "yearly": {str(k.year): round(float(v) * 100, 1) for k, v in yr.items()},
           "mstr_trades": port["trades"].get("MSTR", 0), "kr_trades": det["n"], "kr_exit_reasons": det["exit_reasons"],
           "kr_trade_pct": det["ret_pct"], "kr_top10_share": det["share_top10"], "months_up_pct": round(float((mo > 0).mean() * 100), 1),
           "best_month": round(float(mo.max() * 100), 1), "worst_month": round(float(mo.min() * 100), 1),
           "worst_day": round(float(r.min() * 100), 1), "final_x": round(float(e.iloc[-1] / e.iloc[0]), 2)}
    return port, out


# ─────────────────────────── 몬테카를로 ───────────────────────────
def mc_bootstrap(n_paths, years=10, mean_block=63, seed=20261220):
    idx = pd.bdate_range(START, END)
    lvl = lambda s: s.reindex(s.index.union(idx)).ffill().reindex(idx)  # noqa: E731
    cols = {"KR": DATA["kr"]["kr2014a"], "CASH": DATA["cash"], "NDX": DATA["ndx_krw"], "k_MSTR": DATA["krw"]["MSTR"], "u_MSTR": DATA["usd"]["MSTR"]}
    LV = pd.DataFrame({k: lvl(v) for k, v in cols.items()}).dropna()
    RET = LV.pct_change().fillna(0.0).values
    names = list(LV.columns)
    T = RET.shape[0]
    rng = np.random.default_rng(seed)
    n = 252 * (years + 1)                                      # 첫 1년은 200일선·출렁임 준비 구간(성과에서 뺌)
    eqs, rows = [], []
    di = pd.bdate_range("2000-01-03", periods=n)
    for p in range(n_paths):
        ix = np.empty(n, dtype=int)
        i = rng.integers(T)
        for t in range(n):
            if t > 0 and rng.random() < 1 / mean_block:
                i = rng.integers(T)
            else:
                i = (i + 1) % T
            ix[t] = i
        L = pd.DataFrame(np.cumprod(1 + RET[ix], axis=0), index=di, columns=names)
        d = {"cash": L["CASH"], "ndx_krw": L["NDX"], "kr": {"kr2014a": L["KR"]}, "krw": {"MSTR": L["k_MSTR"]}, "usd": {"MSTR": L["u_MSTR"]}}
        e = simulate(W, RULES, str(di[252].date()), str(di[-1].date()), kr_nm="kr2014a", tax=TAX, data=d)["eq"]
        e = e / e.iloc[0]
        dd = e / e.cummax() - 1
        yrs = (e.index[-1] - e.index[0]).days / 365.25
        y1 = e.iloc[:253]
        rows.append({"cagr": (e.iloc[-1] ** (1 / yrs) - 1) * 100, "mdd": dd.min() * 100, "final": e.iloc[-1], "min": e.min(),
                     "dd1y": (y1 / y1.cummax() - 1).min() * 100, "ret1y": (y1.iloc[-1] - 1) * 100,
                     "uw": int(max((len(s) for s in "".join("1" if v < 0 else "0" for v in dd.values).split("0")), default=0))})
        if p < 400:
            eqs.append(e.values)
        if (p + 1) % 1000 == 0:
            print(f"  부트스트랩 {p + 1}/{n_paths}", flush=True)
    return pd.DataFrame(rows), np.array(eqs), years


def mc_reshuffle(e: pd.Series, n_paths, block=21, seed=7):
    r = e.pct_change().dropna().values
    k = len(r) // block
    blocks = [r[i * block:(i + 1) * block] for i in range(k)] + ([r[k * block:]] if len(r) % block else [])
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n_paths):
        order = rng.permutation(len(blocks))
        x = np.cumprod(1 + np.concatenate([blocks[j] for j in order]))
        out.append((x / np.maximum.accumulate(x) - 1).min() * 100)
    real = float((e / e.cummax() - 1).min() * 100)
    return np.array(out), real


def mc_trades(n_paths, seed=11):
    t = np.array([x["ret"] for x in KR["kr2014a"]["details"][KEY]["trades_all"]])
    rng = np.random.default_rng(seed)
    S = rng.choice(t, size=(n_paths, len(t)), replace=True)
    mean = S.mean(axis=1) * 100
    win = (S > 0).mean(axis=1) * 100
    streak = []
    for row in S[: min(n_paths, 3000)]:
        s = "".join("1" if v <= 0 else "0" for v in row)
        streak.append(max(len(x) for x in s.split("0")))
    real = "".join("1" if v <= 0 else "0" for v in t)
    return {"n": int(len(t)), "real_mean": round(float(t.mean() * 100), 2), "real_win": round(float((t > 0).mean() * 100), 1),
            "mean_p5": round(float(np.percentile(mean, 5)), 2), "mean_p50": round(float(np.percentile(mean, 50)), 2), "mean_p95": round(float(np.percentile(mean, 95)), 2),
            "p_mean_le0": round(float((mean <= 0).mean() * 100), 2), "win_p5": round(float(np.percentile(win, 5)), 1), "win_p95": round(float(np.percentile(win, 95)), 1),
            "streak_real": max(len(x) for x in real.split("0")), "streak_p50": int(np.percentile(streak, 50)), "streak_p95": int(np.percentile(streak, 95))}


def mc_charts(R: pd.DataFrame, EQ: np.ndarray, years: int, sh: np.ndarray, sh_real: float):
    set_font()
    # 4) 경로 부채꼴
    fig, ax = plt.subplots(figsize=(10, 5.2))
    t = np.arange(EQ.shape[1]) / 252
    q = {p: np.percentile(EQ, p, axis=0) for p in (5, 25, 50, 75, 95)}
    ax.fill_between(t, q[5], q[95], color=BLUE, alpha=0.12, lw=0, label="90% 범위(5~95백분위)")
    ax.fill_between(t, q[25], q[75], color=BLUE, alpha=0.28, lw=0, label="50% 범위(25~75백분위)")
    for row in EQ[:40]:
        ax.plot(t, row, color=INK2, lw=0.4, alpha=0.25)
    ax.plot(t, q[50], color=BLUE, lw=2.2, label="중앙값")
    for p in (5, 50, 95):
        ax.annotate(f"{q[p][-1]:.1f}배", (t[-1], q[p][-1]), xytext=(6, 0), textcoords="offset points", fontsize=9, color=INK, va="center")
    ax.axhline(1, color=INK2, lw=0.8, ls="--")
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}배"))
    ax.set_xlabel("년")
    ax.set_title(f"몬테카를로 {len(R):,}개 경로 · {years}년 · 1에서 시작한 자산")
    ax.legend(loc="upper left", frameon=False)
    note(fig, "2014~2026 일별 수익(한국 몫·나스닥·MSTR·단기채를 같은 날짜로 함께)을 평균 63거래일 블록으로 다시 뽑아 이어 붙이고, "
              "같은 규칙(MSTR 200일선·월초 리밸런싱·세금)으로 다시 모의했습니다. 회색 선은 경로 40개 예시.")
    fig.savefig(OUT / "4_montecarlo_paths.png")
    plt.close(fig)

    # 5) CAGR·MDD 분포
    fig, axs = plt.subplots(1, 2, figsize=(11, 4.2))
    for ax, col, lab, fmt in ((axs[0], "cagr", "연복리 수익률(CAGR)", "{:.1f}%"), (axs[1], "mdd", "최대 낙폭(MDD)", "{:.1f}%")):
        v = R[col].values
        ax.hist(v, bins=60, color=BLUE, alpha=0.85, edgecolor="white", linewidth=0.6)
        for p, ls in ((5, ":"), (50, "-"), (95, ":")):
            x = np.percentile(v, p)
            ax.axvline(x, color=INK, lw=1, ls=ls)
            ax.annotate(f"{p}%: " + fmt.format(x), (x, ax.get_ylim()[1] * (0.92 if p != 50 else 0.8)), xytext=(4, 0), textcoords="offset points", fontsize=8, color=INK,
                        bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": "none", "alpha": 0.85})
        ax.set_title(lab)
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v_, _: f"{v_:.0f}%"))
        ax.set_yticks([])
    axs[0].axvline(0, color=ORANGE, lw=1.2)
    fig.suptitle(f"몬테카를로 {len(R):,}개 경로의 {years}년 결과 분포", x=0.01, y=1.04, ha="left", fontweight="bold", color=INK, fontsize=13)
    fig.savefig(OUT / "5_montecarlo_distribution.png")
    plt.close(fig)

    # 6) 순서 섞기 — 같은 수익, 다른 순서일 때 낙폭
    fig, ax = plt.subplots(figsize=(10, 3.8))
    ax.hist(sh, bins=60, color=BLUE, alpha=0.85, edgecolor="white", linewidth=0.6)
    ax.axvline(sh_real, color=ORANGE, lw=2)
    ax.annotate(f"실제 순서 {sh_real:.1f}%", (sh_real, ax.get_ylim()[1] * 0.9), xytext=(6, 0), textcoords="offset points", fontsize=9, color=INK)
    for p in (5, 50):
        x = np.percentile(sh, p)
        ax.axvline(x, color=INK, lw=1, ls=":" if p == 5 else "-")
        ax.annotate(f"{'나쁜 5%' if p == 5 else '중앙'} {x:.1f}%", (x, ax.get_ylim()[1] * (0.75 if p == 5 else 0.6)), xytext=(4, 0), textcoords="offset points", fontsize=8, color=INK,
                    bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": "none", "alpha": 0.85})
    ax.set_yticks([])
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v_, _: f"{v_:.0f}%"))
    ax.set_title(f"같은 수익, 순서만 바꾸면? 최대 낙폭 분포({len(sh):,}번, 21거래일 묶음 섞기)")
    fig.savefig(OUT / "6_montecarlo_reshuffle_mdd.png")
    plt.close(fig)


def main():
    print("백테스트 …", flush=True)
    port, bt = backtest()
    print(json.dumps(bt["portfolio"], ensure_ascii=False))
    print(f"몬테카를로 A(부트스트랩) {N}개 …", flush=True)
    R, EQ, years = mc_bootstrap(N)
    print("몬테카를로 B(순서 섞기) …", flush=True)
    sh, sh_real = mc_reshuffle(port["eq"], N)
    print("몬테카를로 C(거래 재표본) …", flush=True)
    tr = mc_trades(N)
    mc_charts(R, EQ, years, sh, sh_real)
    pc = lambda c, p: round(float(np.percentile(R[c], p)), 2)  # noqa: E731
    mc = {"paths": int(len(R)), "years": years, "mean_block": 63,
          "cagr": {f"p{p}": pc("cagr", p) for p in (1, 5, 25, 50, 75, 95, 99)},
          "mdd": {f"p{p}": pc("mdd", p) for p in (1, 5, 25, 50, 75, 95)},
          "final_x": {f"p{p}": round(float(np.percentile(R["final"], p)), 2) for p in (5, 50, 95)},
          "prob": {"cagr_below_0": round(float((R["cagr"] < 0).mean() * 100), 2), "final_below_start": round(float((R["final"] < 1).mean() * 100), 2),
                   "cagr_below_10": round(float((R["cagr"] < 10).mean() * 100), 2),
                   "mdd_worse_15": round(float((R["mdd"] <= -15).mean() * 100), 1), "mdd_worse_20": round(float((R["mdd"] <= -20).mean() * 100), 1),
                   "mdd_worse_30": round(float((R["mdd"] <= -30).mean() * 100), 1), "mdd_worse_40": round(float((R["mdd"] <= -40).mean() * 100), 1),
                   "mdd_worse_50": round(float((R["mdd"] <= -50).mean() * 100), 2),
                   "ruin_half": round(float((R["min"] <= 0.5).mean() * 100), 2),
                   "dd15_first_year": round(float((R["dd1y"] <= -15).mean() * 100), 1), "loss_first_year": round(float((R["ret1y"] < 0).mean() * 100), 1)},
          "underwater_days_p50": int(np.percentile(R["uw"], 50)), "underwater_days_p95": int(np.percentile(R["uw"], 95)),
          "reshuffle": {"paths": int(len(sh)), "real_mdd": round(sh_real, 2), "p5": round(float(np.percentile(sh, 5)), 2), "p50": round(float(np.percentile(sh, 50)), 2),
                        "p_worse_than_30": round(float((sh <= -30).mean() * 100), 1), "p_worse_than_real": round(float((sh <= sh_real).mean() * 100), 1)},
          "trades": tr}
    res = {"backtest": bt, "montecarlo": mc}
    (OUT / "summary.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(mc, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
