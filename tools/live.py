"""매일 장 마감 뒤 '다음 거래일 주문표'를 만들어 텔레그램으로 보냅니다(이 파일은 주문을 내지 않음 — 주문은 tools/autotrade.py).

전략(한 계좌 균형형, 2026-12 확정 — 한국투자증권 계좌 하나, 모두 원화·국내 상장):
  · 한국 돌파 몫 70% — B:E1|ABC|M|XTM|1|V|L4|I:GLEM|S:EN0|DDT|RG:BS2|YB7H|NOM
      (신용 없이 · 최근 분기 영업이익이 전년보다 줄어든 종목 제외 · 쉬는 돈은 월말에 금이 200일선 위면 금 ETF, 아니면 단기채 ETF)
  · 나스닥100 ETF 15% — 매월 첫 거래일 목표 비중으로 리밸런싱
  · MSTR 15% — 원화 환산 200일선 위면 보유(출렁임 연 90% 넘으면 그만큼 덜), 아니면 단기채. 미국 장에서 통합증거금으로 매매
  모든 비중은 그날 계좌 총평가액 대비(자본 크기는 매일 실제 잔고로 새로 잡음).
비중은 모두 '계좌 총액 대비 %'로만 냅니다(금액·계좌 정보는 이 저장소에 두지 않음). 실제 수량 = 계좌 총액 × 비중 ÷ 가격.

모델 장부: 시작일(LIVE_START, 첫 주문일)부터 같은 규칙으로 매일 처음부터 다시 계산합니다(저장할 상태 없음, 늘 같은 결과).

사용: python tools/live.py [--start 2026-12-10] [--out plan.json] [--dry] [--force]
환경 변수: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID(없으면 보내지 않고 요약 수만 찍음), LIVE_START
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import traceback
import types
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
import trend_screener as ts  # noqa: E402
import backtest as bt  # noqa: E402

KEY = "B:E1|ABC|M|XTM|1|V|L4|I:GLEM|S:EN0|DDT|RG:BS2|YB7H|NOM"
WEIGHTS = {"KR": 0.70, "NDX": 0.15, "MSTR": 0.15}
MSTR_RULE = {"sym": "MSTR", "ma": 200, "vol_n": 60, "vol_tgt": 0.90, "band": 0.10}   # 200일선 위면 보유, 출렁임 연 90% 넘으면 그만큼 덜
ETF = {"SPX": ("360750", "TIGER 미국S&P500"), "GOLD": ("411060", "ACE KRX금현물"), "USD": ("261240", "KODEX 미국달러선물"),
       "NDX": ("133690", "TIGER 미국나스닥100"), "KTB": ("148070", "국고채10년 ETF"), "BOND": ("153130", "KODEX 단기채권")}
KST = dt.timezone(dt.timedelta(hours=9))
WD = "월화수목금토일"


def log(msg: str) -> None:
    print(msg, flush=True)


# ─────────────────────────────── 날짜 ───────────────────────────────
def kr_holidays(years) -> set:
    out = set()
    try:
        import holidays  # type: ignore
        for y in years:
            out |= set(holidays.KR(years=y).keys())
    except Exception:  # noqa: BLE001
        pass
    for y in years:
        for m, dd in ((1, 1), (3, 1), (5, 5), (6, 6), (8, 15), (10, 3), (10, 9), (12, 25)):   # 라이브러리가 없어도 양력 고정 공휴일
            out.add(dt.date(y, m, dd))
        out.add(dt.date(y, 12, 31))          # 한국거래소 연말 휴장
        out.add(dt.date(y, 5, 1))            # 근로자의 날(한국거래소 휴장)
        if y >= 2026:
            out.add(dt.date(y, 7, 17))       # 제헌절(2026년부터 다시 공휴일)
    out.add(dt.date(2026, 6, 3))             # 2026 지방선거
    return out


def next_trading_day(d: dt.date) -> dt.date:
    hol = kr_holidays({d.year, d.year + 1})
    x = d + dt.timedelta(days=1)
    while x.weekday() >= 5 or x in hol:
        x += dt.timedelta(days=1)
    return x


def tick_kr(p: float) -> int:
    """한국거래소 호가 단위(2023년 이후 코스피·코스닥 공통)."""
    for lim, t in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return t
    return 1000


def floor_tick(p: float) -> int:
    t = tick_kr(p)
    return int(math.floor(p / t) * t)


# ─────────────────────────────── 자료 ───────────────────────────────
def series_of(sym_yf: str, sym_fdr: str, start: str) -> pd.Series | None:
    try:
        p, _ = ts.yf_download_ex([sym_yf], start, chunk=1)
        s = p["Close"][sym_yf].dropna()
        if len(s) > 50:
            return s
    except Exception as e:  # noqa: BLE001
        log(f"  ! 야후 {sym_yf} 실패: {e!r}")
    try:
        import FinanceDataReader as fdr
        x = fdr.DataReader(sym_fdr, start)
        s = pd.to_numeric(x["Close"], errors="coerce").dropna()
        if len(s) > 50:
            return s
    except Exception as e:  # noqa: BLE001
        log(f"  ! FDR {sym_fdr} 실패: {e!r}")
    return None


def load_kr_live(cache: Path, live_start: dt.date | None = None) -> dict:
    """스캐너와 같은 시세(한국거래소 공개 자료 + 최근일 보충). 기본 약 2년이라 스캔이 받아 둔 오늘 캐시를 그대로 씁니다.
    장부가 길어지면(시작 후 약 11개월~) 52주·200일선 준비 구간(약 420일)을 더해 더 길게 받습니다."""
    uni = ts.load_universe("kr", cache)
    need = 760
    if live_start is not None:
        need = max(760, (dt.date.today() - live_start).days + 480)
    cfg = types.SimpleNamespace(market="kr", refresh=False, source="auto", hist_days=need)
    panel = ts.load_prices(uni, cfg, cache)
    C = panel["Close"]
    start = str(C.index[0].date())
    m = uni.drop_duplicates("yf").set_index("yf")
    mk = pd.Series({c: ("KOSPI" if str(m["mkt"].get(c, "")) == "KOSPI" else "KOSDAQ") for c in C.columns})
    names = {c: str(m["name"].get(c, c)) for c in C.columns}
    idx = {}
    for key, nm, ysym in (("KOSPI", "ks11", "^KS11"), ("KOSDAQ", "kq11", "^KQ11")):
        d = ts.krx_index(nm, start, cache)
        if d is None or d.empty or "Volume" not in d.columns:
            p, _ = ts.yf_download_ex([ysym], start, chunk=1)
            d = pd.DataFrame({"Close": p["Close"][ysym], "Volume": p["Volume"][ysym]})
        d = d.dropna(subset=["Close"])
        if len(d) and d.index[-1] < C.index[-1]:       # 지수가 종목 시세보다 늦으면 야후로 빈 날을 채움(시장 상태가 하루 밀리지 않게)
            try:
                d = ts.fill_index_tail(d, ysym, C.index[-1])
            except Exception as e:  # noqa: BLE001
                log(f"  ! {key} 지수 보충 실패: {e!r}")
        idx[key] = d
    lag = {k: str(v.index[-1].date()) for k, v in idx.items() if v.index[-1] < C.index[-1]}
    if lag:
        log(f"  ! 지수 시세가 늦음: {lag} → 시장 상태는 그 날짜 기준")
    ia = {}
    kb = series_of("153130.KS", "153130", start)
    if kb is not None:
        ia["KBOND"] = kb
    assets = {}                                   # 쉬는 돈 금 판단용: 금(원화) = 금 선물 × 원/달러 (백테스트와 같음)
    try:
        g_start = str((pd.Timestamp(start) - pd.Timedelta(days=420)).date())
        e2, _ = ts.yf_download_ex(["GC=F", "KRW=X"], g_start, chunk=2)
        for t_ in ("GC=F", "KRW=X"):
            if t_ in e2["Close"].columns and e2["Close"][t_].notna().sum() > 200:
                assets[t_] = e2["Close"][t_].dropna()
    except Exception as e:  # noqa: BLE001
        log(f"  ! 금·환율 시세 실패: {e!r}")
    return {"panel": panel, "idx": idx, "bench": idx["KOSPI"]["Close"], "mkt": mk, "excl": None, "ia": ia, "rf": None,
            "assets": assets, "names": names, "idx_lag": lag, "cache": str(cache)}


def gold_state(D: dict, next_day: dt.date) -> dict | None:
    """쉬는 돈 금 판단(월 1회): 월말 종가에 금(원화)이 200일선 위면 다음 달 금 ETF, 아니면 단기채. 백테스트 GLEM과 같은 계산."""
    A_ = D.get("assets") or {}
    if "GC=F" not in A_ or "KRW=X" not in A_:
        return None
    g = A_["GC=F"]
    fx = A_["KRW=X"].reindex(g.index.union(A_["KRW=X"].index)).ffill().reindex(g.index)
    k = (g * fx).dropna()
    kd = D["panel"]["Close"].index                 # 한국 거래일 기준 200일선(백테스트와 같음)
    k = k.reindex(k.index.union(kd)).ffill().reindex(kd).dropna()
    ma = k.rolling(200, min_periods=200).mean()
    up = (k > ma)
    if ma.dropna().empty:
        return None
    d = k.index
    mend = pd.Series(np.r_[np.asarray(d[1:].month != d[:-1].month), False], index=d)
    last = d[-1]
    if next_day.month != last.month:               # 오늘이 월말 → 오늘 종가로 다음 달 결정
        hold_next, decided = bool(up.iloc[-1]), last
    else:                                          # 이번 달 상태 = 지난 월말 종가 판단
        me = mend[mend].index
        decided = me[-1] if len(me) else last
        hold_next = bool(up.loc[decided])
    return {"hold": hold_next, "decided": str(decided.date()), "px": float(k.iloc[-1]), "ma": float(ma.iloc[-1]),
            "gap": float(k.iloc[-1] / ma.iloc[-1] - 1), "switch_day": next_day.month != last.month}


# ─────────────────────────────── 계산 ───────────────────────────────
def run_sleeve(D: dict, live_start: pd.Timestamp, next_day: dt.date, workers: int) -> dict:
    P = D["panel"]
    dates = P["Close"].index
    # 후보는 시작일 두 달 전부터 계산(돌파 성공률 20일 창 준비). 52주·200일선 계산에 약 260봉이 필요
    sim_from = max(pd.Timestamp(dates[min(len(dates) - 1, 260)]), pd.Timestamp(live_start) - pd.Timedelta(days=60))
    S = bt.build_candidates(D, "kr", sim_from, workers)
    S["mkt_of"] = D["mkt"].reindex(S["syms"]).values
    bt.prepare(S, 100_000_000.0, "kr")
    bt.prepare_idle(S, D, "kr")
    cfg = bt.parse_key(KEY)
    if cfg.get("SEL"):                               # 실적 조건: 매수 신호 난 종목만 DART에서 받음(인증키 DART_API_KEY)
        try:
            bt.prepare_fund(S, Path(D["cache"]), "kr", {cfg["E"]}, first_year=max(2015, live_start.year - 2), quiet=True)
        except Exception as e:  # noqa: BLE001
            log(f"  ! 실적 자료 실패: {e!r} → 실적 조건 없이 계산(자료 없는 종목은 통과하는 규칙과 같음)")
    S["i0"] = int(np.searchsorted(S["dates"], live_start))
    if S["i0"] >= len(S["dates"]):                  # 시작일(첫 매매일)이 아직 안 옴 → 마지막 종가에 빈 계좌로 출발, 첫 주문은 다음 거래일
        S["i0"] = len(S["dates"]) - 1
        S["fresh_i0"] = True
    S["next_date"] = pd.Timestamp(next_day)
    if "KBOND" not in S["ia_ret"]:
        log("  ! 단기채 시세가 없어 쉬는 돈 수익을 기준금리로 대신합니다")
        cfg["IDLE"] = "RATE"
    elif cfg.get("IDLE") not in S["ia_ret"]:
        log(f"  ! 쉬는 돈 {cfg.get('IDLE')} 계산 불가(금·환율 시세 없음) → 단기채로 계산")
        cfg["IDLE"] = "KBOND"
    cfg["PLAN"] = 1
    res = bt.simulate(cfg, S, log_trades=True)
    plan = res["plan"]
    st = {k: str(v.iloc[-1]) for k, v in S["states"].items()}
    plan["market"] = st
    eq = pd.Series(res["eq"], index=S["dates"]).iloc[S["i0"]:].dropna()
    plan["since"] = round((float(eq.iloc[-1]) / 100_000_000.0 - 1) * 100, 2) if len(eq) else 0.0
    plan["live_start"] = str(live_start.date())
    # 쉬는 돈 금 판단: 장부 계산(prepare_idle)과 똑같은 값을 씀(월말 종가에 금이 200일선 위 → 다음 달 금 ETF)
    sig = (S.get("idle_sig") or {}).get("GLE")
    if cfg.get("IDLE") == "GLEM" and sig is not None:
        hold, up200 = sig
        plan["idle_hold_sim"] = bool(up200[-1]) if next_day.month != pd.Timestamp(S["dates"][-1]).month else bool(hold[-1])
    else:
        plan["idle_hold_sim"] = None
    # 실적 자료 상태(최근 60거래일 매수 신호 중 실적이 붙은 수) — 인증키가 없으면 실적 조건이 꺼진 것과 같음
    n_c = n_f = 0
    last_i = len(S["dates"]) - 1
    for t in range(max(0, last_i - 60), last_i + 1):
        for c in S["cbd"].get(cfg["E"], {}).get(t, ()):
            n_c += 1
            n_f += bool(c.get("fd"))
    plan["fund"] = {"key": bool(os.environ.get("DART_API_KEY")), "cands": n_c, "with": n_f}
    return plan


def fmt_px(x: float) -> str:
    return f"{x:,.0f}"


def sleeve_label(k: str) -> str:
    """비중 표의 몫 이름. MSTR은 한국 ETF가 아니라 ETF 표에 없음(월말 알림이 KeyError로 멈춰 계획 파일도 못 만들던 문제)."""
    if k in ETF:
        return f"{ETF[k][1]}({ETF[k][0]})"
    if k == "MSTR":
        return f"MSTR(미국 · 꺼지면 {ETF['BOND'][1]})"
    return k


def build_message(plan: dict, names: dict, next_day: dt.date, rebalance: bool, idx_lag: dict | None = None,
                  gold: dict | None = None) -> str:
    wk = WEIGHTS["KR"]
    L = []
    L.append(f"📋 {next_day:%m-%d}({WD[next_day.weekday()]}) 주문표 · {plan['asof']} 종가 기준")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        L.append("(참고용 · 실제 자동 주문은 서버의 🗓 메시지 기준 — 장부 시작일이 달라 종목·비중이 다를 수 있음)")
    L.append(f"모델 장부 시작 {plan['live_start']} · 돌파 몫 누적 {plan['since']:+.1f}% · 올해 {plan['ytd']:+.1f}%")
    L.append("")
    mk = plan["market"]
    parts = plan["ddm_parts"]
    why = []
    if parts.get("DDT", 1.0) < 1:
        why.append("최근 10번 매매 합계 손실 → 절반")
    if parts.get("YB", 1.0) < 1:
        why.append("올해 −7% 넘게 손실 → 절반")
    if parts.get("BS2", 1.0) < 1:
        why.append(f"최근 돌파 성공률 {plan['bs']:.0%} < 50% → 절반")
    L.append(f"■ 한국 돌파 몫(계좌의 {wk * 100:.1f}%)")
    L.append(f"시장: 코스피 {mk.get('KOSPI', '?')} · 코스닥 {mk.get('KOSDAQ', '?')}" +
             (f" (지수 시세가 늦어 {', '.join(f'{k} {v}' for k, v in idx_lag.items())} 기준)" if idx_lag else ""))
    L.append(f"새 진입 크기 ×{plan['ddm']:g}" + (f" ({'; '.join(why)})" if why else " (줄이는 조건 없음)") +
             f" · 빈 자리 {plan['slots']}/6")
    od = plan["orders"]
    L.append("")
    L.append("▶ 장전 동시호가 매수(08:30~08:59 지정가, 09:01 미체결 취소·추격 안 함)")
    if not od:
        L.append("  없음")
    for k, o in enumerate(od, 1):
        lim = floor_tick(o["limit"])
        stp = floor_tick(o["stop"])
        code = o["sym"].split(".")[0]
        L.append(f"  {k}. {names.get(o['sym'], code)}({code}) {o['g']}등급")
        L.append(f"     지정가 {fmt_px(lim)} · 손절 {fmt_px(stp)}(신호일 종가 {fmt_px(o['close'])} 대비 −{(1 - stp / o['close']) * 100:.1f}%)"
                 f" · 비중 계좌의 {o['w'] * wk:.2f}% (몫의 {o['w']:.1f}%)")
    if plan.get("backups"):
        L.append("  예비(위 주문이 시가>지정가·시가≤손절가로 안 사지면 그 수만큼 순서대로, 시가가 지정가 이하일 때만 09:00 직후 매수)")
        for k, o in enumerate(plan["backups"], 1):
            lim = floor_tick(o["limit"])
            stp = floor_tick(o["stop"])
            code = o["sym"].split(".")[0]
            L.append(f"  예비{k}. {names.get(o['sym'], code)}({code}) {o['g']}등급 · 지정가 {fmt_px(lim)} · 손절 {fmt_px(stp)}"
                     f" · 비중 계좌의 {o['w'] * wk:.2f}%")
    sk = [s for s in plan["skipped"] if s[1] != "자리 없음(최대 종목 수)"]
    full = [s for s in plan["skipped"] if s[1] == "자리 없음(최대 종목 수)"]
    if full:
        L.append(f"  (자리가 없어 넘긴 신호 {len(full)}개)")
    if sk:
        L.append("  (제외: " + ", ".join(f"{names.get(s, s.split('.')[0])}={r}" for s, r in sk[:6]) + ")")
    ex = [p for p in plan["positions"] if p["exit"]]
    L.append("")
    L.append("▶ 시가 매도(동시호가 시장가)")
    if not ex:
        L.append("  없음")
    for p in ex:
        code = p["sym"].split(".")[0]
        L.append(f"  - {names.get(p['sym'], code)}({code}): {p['exit']} · 손익 {p['ret']:+.1f}%")
    hold = [p for p in plan["positions"] if not p["exit"]]
    L.append("")
    L.append("▶ 보유 중(장중 손절가 닿으면 시장가 매도, 갭 하락이면 시가)")
    if not hold:
        L.append("  없음")
    for p in hold:
        code = p["sym"].split(".")[0]
        ts_ = f" · 시간 손절 판정 {p['tstop_in']}거래일 뒤(+5% 미만이면 매도)" if p["tstop_in"] is not None else ""
        L.append(f"  - {names.get(p['sym'], code)}({code}) {p['held']}일째 · 손익 {p['ret']:+.1f}% · 손절 {fmt_px(floor_tick(p['stop']))}"
                 f" · 50일선 {fmt_px(p['sma50'])} · 몫의 {p['w']:.1f}%{ts_}")
    idle = plan.get("kr_idle", "BOND")
    if gold is None:
        why_i = "금 시세를 받지 못해 단기채"
    elif gold["switch_day"]:
        why_i = f"오늘 월말 판단: 금(원화)이 200일선 {'위' if gold['hold'] else '아래'}({gold['gap'] * 100:+.1f}%) → 다음 달 내내 유지"
    else:
        why_i = f"{gold['decided']} 월말 판단 유지"
    L.append(f"  쉬는 돈 → {ETF[idle][1]}({ETF[idle][0]}) · 몫의 약 {plan['cash_w']:.0f}% ({why_i})")
    L.append("")
    ms = plan.get("mstr")
    if ms:
        L.append(f"■ MSTR 몫 {WEIGHTS.get('MSTR', 0) * 100:.0f}% (미국 {ms['asof']} 종가 ${ms['close_usd']:,.2f})")
        L.append(f"  200일선 {'위' if ms['up'] else '아래'}({ms['gap'] * 100:+.1f}%) · 최근 출렁임 연 {ms['vol60'] * 100:.0f}% → "
                 + (f"몫의 {ms['f'] * 100:.0f}%를 MSTR로" if ms['f'] > 0 else "MSTR 없이(단기채·현금)")
                 + " · 오늘 밤 미국 장에서 10%p 넘게 틀어졌으면 맞춤")
        L.append("")
    if rebalance:
        L.append("■ 월초 리밸런싱(내일) — 계좌 총액 대비 목표")
        L.append(f"  한국 돌파 몫 {WEIGHTS['KR'] * 100:.0f}%(주식+쉬는 돈) · "
                 + " · ".join(f"{sleeve_label(k)} {v * 100:.0f}%" for k, v in WEIGHTS.items() if k != "KR"))
        L.append("  주식 포지션은 건드리지 않고 ETF로 맞춤(계좌 총평가액 기준)")
    else:
        L.append("■ 월초 리밸런싱: 내일은 아님")
    L.append("")
    L.append("규칙 기반 신호이며 투자 권유가 아닙니다.")
    return "\n".join(L)


def mstr_signal(m: pd.Series, fx: pd.Series, now: dt.datetime, rule: dict | None = None) -> dict:
    """MSTR 몫 판단(계산만, 시세는 받아 둔 것): 원화 환산 MSTR이 200일선 위면 보유, 최근 60일 출렁임이 연 90%를 넘으면 90/출렁임 만큼만.
    m = MSTR 달러 종가, fx = 원/달러. 미국 장이 아직 안 끝난 날의 봉(장중 값)은 쓰지 않음 — 마감 종가로만 판단."""
    from zoneinfo import ZoneInfo
    R = rule or MSTR_RULE
    m = m.dropna()
    fxd = fx.dropna()
    fxd = fxd[fxd > 0]
    f2 = fxd.reindex(m.index.union(fxd.index)).ffill().reindex(m.index)
    et = now.astimezone(ZoneInfo("America/New_York"))
    closed = et.time() >= dt.time(16, 15)                          # 미국 정규장 마감(16:00) 뒤 15분 여유
    last_ok = pd.Timestamp(et.date()) if closed else pd.Timestamp(et.date()) - pd.Timedelta(days=1)
    k = (m * f2).dropna()
    k = k[k.index <= last_ok]
    if len(k) < R["ma"] + 5:
        raise RuntimeError(f"MSTR 시세 부족({len(k)}일)")
    sma = float(k.rolling(R["ma"]).mean().iloc[-1])
    vol = float(k.pct_change().iloc[-R["vol_n"]:].std() * np.sqrt(252))
    if not (vol == vol and sma == sma and sma > 0):
        raise RuntimeError("MSTR 이평·출렁임 계산 불가")
    up = float(k.iloc[-1]) > sma
    scale = min(1.0, R["vol_tgt"] / vol) if vol > 0 else 1.0
    return {"asof": str(k.index[-1].date()), "close_usd": round(float(m.loc[k.index[-1]]), 2), "krw": round(float(k.iloc[-1])), "sma200": round(sma),
            "gap": round(float(k.iloc[-1]) / sma - 1, 4), "up": up, "vol60": round(vol, 3), "scale": round(scale, 3), "f": round(scale if up else 0.0, 3),
            "band": R["band"], "sym": R["sym"]}


def mstr_state(now: dt.datetime) -> dict:
    """MSTR 몫 판단(미국 장 마감 종가 기준). f = 몫 안에서 MSTR 비율(0~1). 실행기가 오늘 밤 미국 장에서 이 비율에 맞춤(10%p 넘게 틀어졌을 때만)."""
    import yfinance as yf
    R = MSTR_RULE
    px = yf.download([R["sym"], "KRW=X"], start=(now - dt.timedelta(days=500)).strftime("%Y-%m-%d"), auto_adjust=True, progress=False)["Close"]
    return mstr_signal(px[R["sym"]], px["KRW=X"], now, R)


def send_telegram(text: str) -> bool:
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not tok or not chat:
        log("텔레그램 설정 없음(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) → 보내지 않음")
        return False
    import requests
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    ok = True
    for ch in chunks:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", data={"chat_id": chat, "text": ch}, timeout=30)
        if r.status_code != 200:
            log(f"텔레그램 전송 실패: HTTP {r.status_code}")
            ok = False
    return ok


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in kr_holidays({d.year})


def expected_last(now: dt.datetime) -> dt.date:
    """지금 시각에 이미 나와 있어야 할 마지막 종가 날짜(장 마감 15:45 기준)."""
    d = now.date()
    if not (is_trading_day(d) and (now.hour, now.minute) >= (15, 45)):
        d -= dt.timedelta(days=1)
        while not is_trading_day(d):
            d -= dt.timedelta(days=1)
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=os.environ.get("LIVE_START") or "2026-12-21", help="모델 장부 시작일(첫 주문일, 자동매매 시작일과 맞출 것)")
    ap.add_argument("--cache", default=str(ROOT / "trend_data" / "cache"))
    ap.add_argument("--state", default=str(ROOT / "trend_data" / "live_state"), help="보낸 기록(같은 주문표를 두 번 보내지 않게)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2)))
    ap.add_argument("--out", default="", help="계획을 JSON으로 저장(실행기용, 공개 저장소에 올리지 말 것)")
    ap.add_argument("--dry", action="store_true", help="텔레그램으로 보내지 않고 화면에 출력")
    ap.add_argument("--force", action="store_true", help="보낸 기록·시각과 상관없이 마지막 시세로 만들어 보내기(시험용, 기록 안 남김)")
    ap.add_argument("--now", default="", help="시각 흉내(시험용, 예: 2026-12-10T18:20)")
    ap.add_argument("--check", action="store_true", help="점검: 마지막 시세로 계산만 하고 보내지 않음, 기록에는 수만(공개 실행 기록용)")
    a = ap.parse_args()
    if a.check:
        a.force = True
    cache = Path(a.cache)
    cache.mkdir(parents=True, exist_ok=True)
    state = Path(a.state)
    state.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=KST) if a.now else dt.datetime.now(KST)
    live_start = pd.Timestamp(a.start)

    def mark(name: str, text: str = "") -> None:
        if not a.force and not a.dry:
            (state / name).write_text(text or now.isoformat(), encoding="utf-8")

    def tell(text: str) -> bool:
        if a.check:
            log(f"[점검] 메시지 {len(text.splitlines())}줄 만들어짐(보내지 않음)")
            return True
        if a.dry:
            print(text)
            return True
        return send_telegram(text)

    D = load_kr_live(cache, live_start.date())
    last = D["panel"]["Close"].index[-1].date()
    if a.now:                                   # 시험: 그 시각에 있었을 시세까지만
        cut = pd.Timestamp(min(last, expected_last(now)))
        D["panel"] = {f: v.loc[:cut] for f, v in D["panel"].items()}
        D["idx"] = {k: v.loc[:cut] for k, v in D["idx"].items()}
        D["bench"] = D["idx"]["KOSPI"]["Close"]
        last = D["panel"]["Close"].index[-1].date()
    exp = expected_last(now)
    log(f"지금 {now:%m-%d %H:%M} · 마지막 시세 {last} · 나와 있어야 할 시세 {exp}")
    # 예약 실행은 늦거나 여러 번 옴(스캔 직후 + 18:20·19:20·21:20·다음 날 07:40). 같은 시세로는 한 번만 보냄.
    if last < exp and not a.force:
        evening = is_trading_day(now.date()) and exp == now.date() and (now.hour, now.minute) < (20, 30)
        if evening:
            log("오늘 시세가 아직 없음 → 다음 실행에서 다시 시도")
        elif not (state / f"warn_{exp}").exists():
            log(f"{exp} 시세가 없음 → 경고 보냄")
            if tell(f"⚠ {exp:%m-%d} 장 마감 시세가 아직 들어오지 않아 다음 거래일 주문표를 만들지 못했습니다(마지막 시세 {last}).\n"
                    "다음 예약 시각에 다시 시도합니다. 장 시작 전까지 주문표가 안 오면 신규 매수는 쉬고, 보유 종목은 기존 손절가를 지키세요."):
                mark(f"warn_{exp}")
        else:
            log(f"{exp} 시세 없음 경고는 이미 보냄")
        return 0
    nd = next_trading_day(last)
    if (state / f"sent_{last}").exists() and not a.force:
        log(f"{last} 시세 주문표는 이미 보냄 → 건너뜀")
        return 0
    open_ = dt.datetime.combine(nd, dt.time(8, 25), KST)
    close_ = dt.datetime.combine(nd, dt.time(15, 20), KST)
    late = now > open_
    if late and now > close_ and not a.force:
        log(f"{nd} 장이 이미 끝남 → 주문표 대신 지연 알림")
        if not (state / f"late_{last}").exists():
            if tell(f"⚠ {nd:%m-%d} 주문표가 실행 지연으로 제때 만들어지지 못했습니다. 놓친 신호는 다음 주문표의 보유 목록에 반영됩니다."):
                mark(f"late_{last}")
        return 0
    plan = run_sleeve(D, live_start, nd, a.workers)      # 시작일이 아직이면 마지막 종가에 빈 장부로 출발(run_sleeve 안에서)
    gold = None
    try:
        gold = gold_state(D, nd)
    except Exception as e:  # noqa: BLE001
        log(f"  ! 금 판단 실패: {e!r}")
    rebalance = nd.month != last.month
    plan["gold"] = gold
    plan["rebalance"] = rebalance
    plan["weights"] = WEIGHTS
    plan["etf"] = ETF
    try:
        plan["mstr"] = mstr_state(now)
    except Exception as e:  # noqa: BLE001
        plan["mstr"] = None
        log(f"  ! MSTR 판단 실패: {e!r} → 이 계획엔 MSTR 판단 없음(실행기는 5일 안의 가장 최근 판단을 쓰고, 없으면 MSTR 몫을 그대로 둠)")
    sim_idle = plan.get("idle_hold_sim")
    plan["kr_idle"] = "GOLD" if sim_idle else "BOND"
    if gold is not None and sim_idle is not None and gold["hold"] != sim_idle:
        log("  ! 금 판단: 장부 계산과 확인 계산이 다름 → 장부 계산 쪽을 씀")
    plan["key"] = KEY
    plan["names"] = {s: D["names"].get(s, s) for s in [o["sym"] for o in plan["orders"] + plan["backups"]] + [p["sym"] for p in plan["positions"]]}
    if a.out:                                   # 계획 파일은 알림 문구보다 먼저 씀: 문구 오류가 실행기의 계획을 막지 않게
        Path(a.out).write_text(json.dumps(plan, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    try:
        msg = build_message(plan, D["names"], nd, rebalance, D.get("idx_lag"), gold)
    except Exception as e:  # noqa: BLE001
        log(f"  ! 알림 문구 만들기 실패: {e!r}\n{traceback.format_exc()}")
        msg = (f"⚠ {nd:%m-%d} 주문표는 만들었지만 알림 문구를 만드는 중 오류({type(e).__name__})가 났습니다.\n"
               f"매수 {len(plan['orders'])} · 매도 {sum(1 for p in plan['positions'] if p['exit'])} · 보유 {len(plan['positions'])}"
               f"{' · 내일 월초 리밸런싱' if rebalance else ''}. 자동매매는 계획대로 진행합니다.")
    if late:
        msg = (f"⚠ 늦게 도착한 주문표({now:%H:%M}): 장전 동시호가가 지나서 매수는 건너뛰세요. "
               "시가 매도 항목이 있으면 지금 시장가로 정리하세요.\n\n") + msg
    # 공개 실행 기록에는 수만 남김(종목·비중은 텔레그램으로만)
    log(f"주문표 {plan['asof']} → {nd}: 매수 {len(plan['orders'])} · 매도 {sum(1 for p in plan['positions'] if p['exit'])}"
        f" · 보유 {len(plan['positions'])} · 크기 ×{plan['ddm']:g} · 장부 시작 {plan['live_start']} 이후 몫 {plan['since']:+.1f}%"
        f" · 금 판단 {'일치' if gold is None or sim_idle is None or gold['hold'] == sim_idle else '불일치'}"
        f" · 실적 자료 {plan['fund']['with']}/{plan['fund']['cands']}{'' if plan['fund']['key'] else ' (DART 키 없음 → 실적 조건 꺼짐)'}"
        f" · 쉬는 돈 {plan['kr_idle']}"
        f" · MSTR 판단 {'있음' if plan.get('mstr') else '실패'}"
        f" · 리밸런싱 {'예' if rebalance else '아니오'}{' · 늦음' if late else ''}")
    if not tell(msg):
        log("주문표 전송 실패 → 다음 예약 시각에 다시 시도(이번 실행은 실패로 표시해 GitHub 알림이 가게 함)")
        return 1
    mark(f"sent_{last}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
