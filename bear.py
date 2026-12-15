"""약세(공매도·풋 후보) 스캔 — 미국 주식만.

강세 스캔(미너비니·오닐)을 거꾸로 뒤집은 규칙입니다.
  1) 하락 추세 템플릿(4단계): 주가 < 150·200일선, 150 < 200일선, 200일선 1개월 하락, 50 < 150·200일선,
     주가 < 50일선, 52주 고점 대비 −25% 이하, 52주 저점 대비 +33% 이내, RS 30 이하
  2) 약세 베이스: 반등 폭이 점점 줄어드는 모양(거꾸로 된 VCP). 가격을 뒤집어(1/가격) 강세와 같은
     analyze_base 규칙을 그대로 씁니다. 하방 피벗 = 베이스 바닥(지지선), 손절 = 그 뒤 반등 고점 위.
  3) 실적 악화 등급: 나빠질수록 높은 등급(A = 가장 나쁨)
  4) 상태: 하방 피벗 위 +5% 밖 대기 / 0~+5% 붕괴 임박 / 0~−5% 진입 범위 / −5% 밖 추격 금지
  5) 시장 날씨 반대로: 조정이면 100%, 상승 확인이면 0%. 미국은 나스닥·S&P 중 '강한 쪽' 기준(보수적으로)
  6) 수량: 위험 1% × 시장 × 등급, 분할 50/30/20을 하방 피벗 −0/−2.5/−5%에

결과 표의 열 이름은 강세와 같습니다(화면 코드를 같이 쓰려고). '상태' 값도 같은 키를 쓰고
화면에서만 약세 이름으로 바꿔 보여 줍니다: 매수 범위 → 진입 범위, 피벗 임박 → 붕괴 임박.
"""
from __future__ import annotations

import datetime as dt
import math
import time

import numpy as np
import pandas as pd

import trend_screener as ts

SIDE = "bear"
MAX_ROWS = 120                 # 결과·차트로 싣는 최대 종목 수(점수순)
MIN_PRICE = 10.0               # 공매도는 싼 주식·얇은 거래에서 크게 다칠 수 있어 강세보다 엄격하게
MIN_AVG_VOL = 500_000
RS_MAX, RS_STRONG = 30, 20     # 강세의 70·80을 뒤집은 값
CRASH_1M = 0.30                # 1개월 −30% 넘게 빠졌으면 과매도 반등 위험으로 제외
BEAR_RULES = {"조정": (1.0, 100.0), "상승 시도(FTD 후)": (0.5, 50.0), "압력 받는 상승": (0.5, 50.0), "상승 확인": (0.0, 0.0)}
SHORT_STEPS = [(0.5, 1.000), (0.3, 0.975), (0.2, 0.950)]
CHECK_NAMES = ["주가 < 150·200일선", "150일선 < 200일선", "200일선 1개월 하락", "50일선 < 150·200일선",
               "주가 < 50일선", "52주 고점 대비 −25% 이하", "52주 저점 대비 +33% 이내"]


def bear_rules(state: str) -> tuple:
    return BEAR_RULES.get(state, (0.5, 50.0))


def market_state_bear(states: dict, cfg) -> tuple:
    """미국 약세: 나스닥·S&P 중 강한 쪽(공매도에 덜 유리한 쪽) 기준."""
    if getattr(cfg, "market_state", None):
        return cfg.market_state, f"{cfg.market_state} (직접 지정)"
    cand = [s for s in states.values() if s.get("state") not in (None, "알 수 없음")]
    if not cand:
        return "알 수 없음", "알 수 없음(지수 데이터 없음)"
    best = min(cand, key=lambda s: bear_rules(s["state"])[0])
    return best["state"], f"{best['state']} ({best['label']} 기준)"


# ─────────────────────────────── 하락 추세 템플릿 ───────────────────────────────
def bear_frames(C, H, L, year: int = 252) -> dict:
    fr = ts.tt_frames(C, H, L, year)
    m1 = round(year / 12)
    s50, s150, s200 = fr["sma50"], fr["sma150"], fr["sma200"]
    cond = {
        "b1": (C < s150) & (C < s200),
        "b2": s150 < s200,
        "b3": s200 < s200.shift(m1 + 1),
        "b4": (s50 < s150) & (s50 < s200),
        "b5": C < s50,
        "b6": C <= fr["hi52"] * 0.75,
        "b7": C <= fr["lo52"] * 1.33,
    }
    ok = cond["b1"] & cond["b2"] & cond["b3"] & cond["b4"] & cond["b5"] & cond["b6"] & cond["b7"]
    return {**fr, "bcond": cond, "bear_ok": ok}


# ─────────────────────────────── 약세 베이스 ───────────────────────────────
def _inv(h, lo):
    with np.errstate(divide="ignore", invalid="ignore"):
        ih = 1.0 / np.asarray(lo, dtype=float)
        il = 1.0 / np.asarray(high_safe(h), dtype=float)
    return ih, il


def high_safe(h):
    return np.where(np.asarray(h, dtype=float) > 0, h, np.nan)


def analyze_bear_base(high, low, lb: int, rb: int) -> dict | None:
    """가격을 뒤집어(1/가격) 강세 베이스 규칙을 그대로 적용합니다.
    support = 지지선(하방 피벗), stop_high = 그 뒤 최고가, contractions = 반등 깊이(반등 고점 대비 되밀림 비율)."""
    ih, il = _inv(high, low)
    b = ts.analyze_base(ih, il, lb, rb)
    if b is None or not np.isfinite(b["pivot"]) or b["pivot"] <= 0:
        return None
    sh = 1.0 / b["stop_low"] if np.isfinite(b["stop_low"]) and b["stop_low"] > 0 else np.nan
    return {"support": 1.0 / b["pivot"], "stop_high": sh, "contractions": b["contractions"],
            "base_start": b["base_start"], "base_len": b["base_len"], "base_low": 1.0 / b["base_high"]}


def rally_pct(depth: float) -> float:
    """뒤집은 수축 깊이 d → 그 반등의 상승률(저점 대비)."""
    return 1.0 / (1.0 - depth) - 1.0 if depth < 1 else float("inf")


def bear_metrics(c: pd.Series, h: pd.Series, l: pd.Series, v: pd.Series, cfg) -> dict | None:
    hs = h.dropna()
    if hs.empty:
        return None
    base = analyze_bear_base(hs.values[-320:], l.reindex(hs.index).values[-320:], cfg.piv_left, cfg.piv_right)
    if base is None:
        return None
    vv = v.reindex(c.index).astype(float).values
    cc = c.astype(float).values
    avg50p = np.nanmean(vv[-51:-1]) if len(vv) > 51 else np.nan
    vol10p = np.nanmean(vv[-11:-1])
    min10p = np.nanmin(vv[-11:-1])
    diff = np.diff(cc[-51:])
    vlast = vv[-len(diff):] if len(diff) else vv[:0]
    upv, dnv = np.nansum(vlast[diff > 0]), np.nansum(vlast[diff < 0])
    hh, ll = h.reindex(c.index).values, l.reindex(c.index).values
    out = dict(base)
    out.update(avg50p=avg50p,
               range20=np.nanmax(hh[-20:]) / np.nanmin(ll[-20:]) - 1 if len(hh) >= 20 else np.nan,
               range10=np.nanmax(hh[-10:]) / np.nanmin(ll[-10:]) - 1 if len(hh) >= 10 else np.nan,
               vol10_ratio=vol10p / avg50p if avg50p > 0 else np.nan,
               min10_ratio=min10p / avg50p if avg50p > 0 else np.nan,
               ud=upv / dnv if dnv > 0 else np.nan,
               vol_today=vv[-1] / avg50p if avg50p > 0 else np.nan)
    return out


# ─────────────────────────────── 실적 악화 등급 ───────────────────────────────
def bear_earnings_grade(f: dict, eps_min: float = 25.0, rev_min: float = 20.0):
    """나빠질수록 점수가 높습니다(0~100). A ≥ 65, B ≥ 45, 그 밖 C.
    D = 실적이 오히려 좋아지는 중(흑자 전환·고성장): 공매도에 불리."""
    if not f:
        return None, None, ["실적 자료 없음"]
    if f.get("stale"):
        return None, None, [f"최근 분기 자료가 오래됨({f.get('last_end')}): 등급 매기지 않음"]
    parts, why = [], []
    eg, rg = f.get("eps_g"), f.get("rev_g")
    basis = f.get("eps_basis") or "EPS"
    if f.get("turnaround"):
        parts.append((0, 30)); why.append(f"분기 {basis} 흑자 전환(악화 아님)")
    elif f.get("loss"):
        parts.append((30, 30)); why.append("분기 적자")
    elif eg is not None:
        pts = 30 if eg <= -0.25 else 22 if eg < 0 else 8 if eg < 0.10 else 0
        parts.append((pts, 30)); why.append(f"분기 {basis} {eg * 100:+.0f}%")
    if f.get("eps_accel") is not None:
        parts.append((0 if f["eps_accel"] else 15, 15)); why.append("이익 성장 가속(악화 아님)" if f["eps_accel"] else "이익 둔화")
    if rg is not None:
        pts = 20 if rg < 0 else 12 if rg < 0.10 else 4 if rg < rev_min / 100 else 0
        parts.append((pts, 20)); why.append(f"분기 매출 {rg * 100:+.0f}%")
    if f.get("rev_accel") is not None:
        parts.append((0 if f["rev_accel"] else 5, 5)); why.append("매출 가속" if f["rev_accel"] else "매출 둔화")
    if f.get("margin_up") is not None:
        parts.append((0 if f["margin_up"] else 10, 10)); why.append("이익률 개선" if f["margin_up"] else "이익률 하락")
    ag = f.get("eps_annual_g")
    if ag is not None:
        pts = 0 if ag == "turn" else 10 if isinstance(ag, float) and ag < 0 else 5 if isinstance(ag, float) and ag < 0.10 else 0
        parts.append((pts, 10)); why.append("연간 흑자 전환" if ag == "turn" else f"연간 {basis} {ag * 100:+.0f}%")
    if f.get("roe") is not None:
        r = f["roe"]
        parts.append((10 if r < 0.05 else 5 if r < 0.10 else 0, 10)); why.append(f"ROE {r * 100:.0f}%")
    core = (eg is not None or f.get("turnaround") or f.get("loss")) or rg is not None
    if not parts or not core:
        return None, None, ["실적 자료 없음"]
    score = 100.0 * sum(a for a, _ in parts) / sum(b for _, b in parts)
    grade = "A" if score >= 65 else "B" if score >= 45 else "C"
    better = f.get("turnaround") or (eg is not None and eg >= eps_min / 100) or (rg is not None and rg >= rev_min / 100)
    if score < 25 and better:
        grade = "D"; why.append("실적이 좋아지는 중: 공매도에 불리")
    return score, grade, why


# ─────────────────────────────── 수량(공매도) ───────────────────────────────
def size_short(entry: float, stop: float, equity: float, risk_pct: float, cap_pct: float, pyramid: bool = True) -> dict:
    """공매도 수량 = (계좌 × 위험%) ÷ (손절가 − 평균 진입가), 비중 상한 안에서.
    분할이면 하방 피벗 −0/−2.5/−5%에 50/30/20%(내려갈수록 더 파는 피라미딩)."""
    out = {"shares": 0, "tranches": [], "avg": np.nan, "value": 0.0, "weight": 0.0, "risk_act": 0.0, "cap_bound": False}
    if not (np.isfinite(entry) and np.isfinite(stop)) or entry <= 0 or equity <= 0:
        return out
    steps = SHORT_STEPS if pyramid else [(1.0, 1.0)]
    prices = [ts.round_price(entry * m, "us", up=False) for _, m in steps]
    avg = float(np.dot([w for w, _ in steps], prices))
    out["avg"] = avg
    per = stop - avg
    if risk_pct <= 0 or per <= 0:
        out["tranches"] = [(0, p) for p in prices]
        return out
    by_risk = math.floor(equity * risk_pct / 100 / per)
    by_cap = math.floor(equity * cap_pct / 100 / avg)
    n = max(min(by_risk, by_cap), 0)
    out["cap_bound"] = by_cap < by_risk
    if pyramid and n > 0:
        n1, n2 = int(round(n * 0.5)), int(round(n * 0.3))
        counts = [n1, n2, n - n1 - n2]
    else:
        counts = [n]
    out["tranches"] = list(zip(counts, prices))
    cost = sum(a * b for a, b in out["tranches"])
    out.update(shares=n, value=cost, weight=cost / equity * 100,
               risk_act=sum(a * (stop - b) for a, b in out["tranches"]) / equity * 100)
    return out


# ─────────────────────────────── 한 줄 만들기(스캔·차트 공용) ───────────────────────────────
def derive_bear(r: dict, cfg) -> dict:
    lo52 = r.get("lo52") or 0
    r["prox"] = float(np.clip(100 * (1 - (r["close"] / lo52 - 1) / 0.33), 0, 100)) if lo52 > 0 else 0.0
    r["stop_nat"] = r["stop_high"] * (1 + cfg.stop_buffer / 100) if np.isfinite(r.get("stop_high", np.nan)) else np.nan
    r["dist"] = r["close"] / r["support"] - 1
    r["q2"] = ts.vcp_shape_ok(r["contractions"])
    r["q3"] = bool((r["vol10_ratio"] <= cfg.dry) or (r["min10_ratio"] <= 0.5))
    rs = r.get("rs")
    if rs is not None and np.isfinite(rs):
        r["rs_ok"], r["q4"] = bool(rs <= RS_MAX), bool(rs <= RS_STRONG)
    else:
        r["rs_ok"] = r["q4"] = False
    return r


def make_bear_row(r: dict, m, f: dict, st: str, st_label: str, cfg, equity: float, fx: float) -> dict:
    """약세 등급·진입 시점·손절(위쪽)·공매도 수량."""
    fs, egrade, ewhy = bear_earnings_grade(f or {}, cfg.eps_min, cfg.rev_min)
    flags = list((f or {}).get("flags") or [])
    d = r["dist"]
    bz, nz = cfg.buy_zone / 100, cfg.near_zone / 100
    if d < -bz:
        status = "추격 금지"
    elif d < 0:
        status = "매수 범위"        # 화면 이름: 진입 범위
    elif d <= nz:
        status = "피벗 임박"        # 화면 이름: 붕괴 임박
    else:
        status = "대기"
    entry_raw = r["close"] if status == "매수 범위" else r["support"]
    entry = ts.round_price(entry_raw, "us", up=False)
    cap_stop = entry * (1 + cfg.max_stop / 100)
    floor_stop = entry * (1 + cfg.min_stop / 100)
    nat = r["stop_nat"] if np.isfinite(r.get("stop_nat", np.nan)) else cap_stop
    capped = bool(nat > cap_stop)
    widened = bool(nat < floor_stop)
    stop = ts.round_price(max(min(nat, cap_stop), floor_stop), "us", up=True)
    q1 = not capped
    prereq = bool(r["bear_ok"]) and bool(r["rs_ok"])
    chart_grade = ts.grade_from(prereq, [q1, r["q2"], r["q3"], r["q4"]])
    severe = [x for x in flags if x.get("level") == "severe"]
    grade, gwhy = ts.combine_grade(chart_grade, egrade, severe, "실적 악화")
    m_mult = bear_rules(st)[0]
    notes = []
    risk = min(cfg.risk * m_mult * ts.GRADE_MULT[grade] * ts.PHASE_MULT[cfg.phase], ts.RISK_CEILING)
    if status == "추격 금지":
        notes.append("하방 피벗에서 5% 넘게 내려감: 다음 반등·약세 베이스 대기")
        risk = 0.0
    r10, r20 = r.get("range10", np.nan), r.get("range20", np.nan)
    pinned = bool((np.isfinite(r10) and r10 < 0.02) or (np.isfinite(r20) and r20 < 0.025))
    if pinned:
        k, v = (10, r10) if np.isfinite(r10) and r10 < 0.02 else (20, r20)
        notes.append(f"최근 {k}일 변동폭 {v * 100:.1f}%: 공개매수·합병 등으로 가격이 묶였을 수 있어 제외")
        risk, grade = 0.0, "D"
    crash = bool(np.isfinite(r.get("ret1m", np.nan)) and r["ret1m"] < -CRASH_1M)
    if crash:
        notes.append(f"1개월 {r['ret1m'] * 100:.0f}% 급락: 과매도 반등 위험으로 제외")
        risk = 0.0
    seq0 = ts.vcp_sequence(r["contractions"])
    if seq0 and rally_pct(seq0[0]) > 0.50:
        notes.append(f"반등이 큼(최대 +{rally_pct(seq0[0]) * 100:.0f}%): 깊은 베이스는 실패가 잦음")
    if m_mult == 0:
        notes.append("시장 상승 확인: 신규 공매도 금지(관심목록만 유지)")
    if grade == "D":
        notes.append("등급 D: 진입 대상 아님" if chart_grade == "D" else f"최종 등급 D(차트 {chart_grade}): {gwhy[-1]}")
    for x in flags:
        if x.get("level") == "severe":
            notes.append(f"공시 {x['date']}: {x['text']}")
        elif x.get("level") == "caution" and str(x.get("text", "")).startswith("주식 발행"):
            notes.append(f"공시 {x['date']}: 주식 희석(약세 요인) — {x['text']}")
    if f and f.get("stale"):
        notes.append(f"실적 자료가 오래됨(최근 분기 {f.get('last_end')})")
    if capped:
        notes.append(f"반등 고점이 {cfg.max_stop:g}% 밖: 최대 손절선 적용, 반등이 더 줄기를 기다리기 권장")
    if widened:
        notes.append(f"반등이 매우 작아 손절폭을 최소 {cfg.min_stop:g}%로 넓힘")
    pos = size_short(entry, stop, equity, risk, cfg.cap_us, pyramid=not cfg.no_pyramid)
    if pos["cap_bound"] and pos["shares"] > 0:
        notes.append(f"비중 상한 {cfg.cap_us:g}% 적용")
    crossed = bool(r["prev_close"] >= r["support"] > r["close"])
    brk = ""
    if crossed:
        ok = r["vol_today"] >= 1 + cfg.breakout_vol / 100
        brk = f"이탈 {'거래량 확인' if ok else '거래량 부족'}({r['vol_today']:.1f}배)"
        if not ok:
            notes.append("거래량 없는 이탈: 다음 날 확인")
    if r["base_len"] < 15:
        notes.append("베이스가 3주 미만으로 짧음")
    ne = f.get("next_earn") if f else None
    if ne and isinstance(ne, dt.date):
        dd = (ne - ts.market_now("us").date()).days
        if 0 <= dd <= 10:
            notes.append(f"실적 발표 D-{dd}: 발표 전 신규 공매도는 위험(갭 상승)")
    w = ts.SCORE_WEIGHTS["us"]
    rs_val = r.get("rs")
    sc = {"rs": 100 - rs_val if rs_val is not None and np.isfinite(rs_val) else 30.0,
          "setup": 100 * (int(q1) + int(r["q2"]) + int(r["q3"])) / 3, "prox": r["prox"],
          "fund": fs if fs is not None else 50.0}
    score = sum(w[k] * v for k, v in sc.items()) / sum(w[k] for k in sc)
    if pinned:
        score *= 0.5
    tr = pos["tranches"] + [(0, np.nan)] * (3 - len(pos["tranches"]))
    sym = m.get("yf", "")
    seq = ts.vcp_sequence(r["contractions"])
    return {
        "종목": m.get("sym", sym), "종목명": m.get("name", sym), "시장": m.get("mkt", ""),
        "종가": r["close"], "등급": grade, "종합점수": round(score, 1),
        "차트등급": chart_grade, "실적등급": egrade or "-",
        "등급근거": " / ".join(gwhy), "실적근거": " / ".join(ewhy),
        "실적출처": (f or {}).get("source", "") if egrade else "", "실적기준": (f or {}).get("last_end", "") if egrade else "",
        "RS등급": int(rs_val) if rs_val is not None and np.isfinite(rs_val) else None, "RS출처": "유니버스 순위",
        "RS선신고가": "",
        "52주고가대비%": round((r["close"] / r["hi52"] - 1) * 100, 1) if r.get("hi52") else None,
        "1개월%": round(r["ret1m"] * 100, 1) if np.isfinite(r.get("ret1m", np.nan)) else None,
        "템플릿충족": f"{int(r['tt_count'])}/8",
        "스테이지": "4단계" if r["bear_ok"] else "",
        "200일선상승일": None,
        "수축(%)": " > ".join(f"{rally_pct(x) * 100:.0f}" for x in seq),
        "VCP형태": "O" if r["q2"] else "X",
        "베이스(일)": int(r["base_len"]),
        "피벗": ts.round_price(r["support"], "us", up=False),
        "피벗대비%": round(d * 100, 1), "상태": status, "오늘돌파": brk,
        "손절가": stop, "손절폭%": round((stop - entry) / entry * 100, 1),
        "손절적정": "O" if q1 else "X",
        "거래량10/50": round(r["vol10_ratio"], 2) if np.isfinite(r["vol10_ratio"]) else None,
        "최저거래량/50": round(r["min10_ratio"], 2) if np.isfinite(r["min10_ratio"]) else None,
        "거래량수축": "O" if r["q3"] else "X",
        "U/D거래량비": round(r["ud"], 2) if np.isfinite(r["ud"]) else None,
        "오늘거래량배": round(r["vol_today"], 2) if np.isfinite(r["vol_today"]) else None,
        "돌파거래량": (round(float(r["avg50p"]) * (1 + cfg.breakout_vol / 100))
                     if np.isfinite(r.get("avg50p", np.nan)) and r.get("avg50p", 0) > 0 else None),
        "EPS성장%": None if not f or f.get("eps_g") is None else round(f["eps_g"] * 100, 0),
        "흑자전환": "O" if f and f.get("turnaround") else "",
        "EPS가속": {True: "O", False: "X"}.get(f.get("eps_accel") if f else None, ""),
        "매출성장%": None if not f or f.get("rev_g") is None else round(f["rev_g"] * 100, 0),
        "ROE%": None if not f or f.get("roe") is None else round(f["roe"] * 100, 0),
        "실적점수": None if fs is None else round(fs, 0),
        "다음실적발표": (f.get("next_earn") if f else None) or "",
        "외국인5일(억)": None, "기관5일(억)": None,
        "시장상태": st_label,
        "위험%": round(risk, 2), "총수량": pos["shares"],
        "1차수량": tr[0][0], "1차가격": tr[0][1], "2차수량": tr[1][0], "2차가격": tr[1][1],
        "3차수량": tr[2][0], "3차가격": tr[2][1],
        "평균단가": round(pos["avg"], 2) if np.isfinite(pos["avg"]) else None,
        "투자금(현지)": round(pos["value"], 2), "투자금(원)": round(pos["value"] * fx),
        "비중%": round(pos["weight"], 1), "실제위험%": round(pos["risk_act"], 2),
        "최대손실(원)": round(pos["risk_act"] / 100 * equity * fx),
        "비고": " / ".join(notes), "TV심볼": m.get("tv", sym),
        "_yf": sym, "_entry": entry, "_cap": cfg.cap_us, "_capped": capped, "_widened": widened, "_q": [q1, r["q2"], r["q3"], r["q4"]],
        "_m_mult": m_mult, "_g_mult": ts.GRADE_MULT[grade], "_p_mult": ts.PHASE_MULT[cfg.phase], "_state": st,
        "_surge": crash, "_pinned": pinned, "_noBuy": risk == 0.0, "_flags": flags[:8], "_side": SIDE,
    }


# ─────────────────────────────── 스캔 ───────────────────────────────
def scan(app, cfg, max_rows: int = MAX_ROWS) -> dict:
    """강세 미국 스캔이 끝난 뒤(app.scan['us']에 가격 패널이 있을 때) 호출합니다."""
    t0 = time.time()
    S = app.scan["us"]
    panel = S.get("panel")
    if panel is None:
        raise RuntimeError("미국 가격 데이터가 없어 약세 스캔을 못 했습니다(강세 스캔 실패)")
    uni = app.universe("us")
    meta = uni.drop_duplicates("yf").set_index("yf", drop=False)
    cols = [c for c in panel["Close"].columns if c in meta.index]
    panel = {f: (panel[f][cols] if not panel[f].empty else panel[f]) for f in ts.FIELDS}
    yb = ts.year_bars("us")
    C = panel["Close"].astype(float).ffill(limit=3)
    H = panel["High"].reindex_like(C).astype(float).fillna(C)
    L = panel["Low"].reindex_like(C).astype(float).fillna(C)
    V = panel["Volume"].reindex_like(C).astype(float).fillna(0)
    fr = bear_frames(C, H, L, yb)
    rs = (fr["rs_raw"].rank(axis=1, pct=True) * 98 + 1).round()
    bt = fr["bear_ok"] & (rs <= RS_MAX)
    valid = C.iloc[-1].notna() & rs.iloc[-1].notna()
    i20 = -21 if len(C) > 21 else 0
    m1 = round(yb / 12) + 1
    breadth = {"date": C.index[-1].date(), "universe": int(valid.sum()), "tt_now": int(bt.iloc[-1].sum()),
               "tt_20d": int(bt.iloc[i20].sum()),
               "below200": float((C.iloc[-1] < fr["sma200"].iloc[-1])[valid].mean() * 100) if valid.any() else float("nan")}
    last = pd.DataFrame({
        "close": C.iloc[-1], "prev_close": C.iloc[-2], "hi52": fr["hi52"].iloc[-1], "lo52": fr["lo52"].iloc[-1],
        "rs": rs.iloc[-1], "ret1m": C.iloc[-1] / C.iloc[-m1] - 1, "avgvol50": V.rolling(50).mean().iloc[-1],
        **{k: v.iloc[-1] for k, v in fr["bcond"].items()}, "bear_ok": fr["bear_ok"].iloc[-1], "bt": bt.iloc[-1]})
    last["tt_count"] = last[list(fr["bcond"])].sum(axis=1) + (last["rs"] <= RS_MAX)
    liquid = (last["close"] >= MIN_PRICE) & (last["avgvol50"] >= MIN_AVG_VOL)
    pool = last[last["bt"].fillna(False).astype(bool) & liquid.fillna(False)]
    rows = []
    for sym, r in pool.iterrows():
        bm = bear_metrics(C[sym], H[sym], L[sym], V[sym], cfg)
        if bm is None:
            continue
        rows.append(derive_bear({"yf": sym, **r.to_dict(), **bm}, cfg))
    w = ts.SCORE_WEIGHTS["us"]
    for x in rows:
        x["pre_score"] = w["rs"] * (100 - x["rs"]) + w["setup"] * 100 * (int(x["q2"]) + int(x["q3"])) / 2 + w["prox"] * x["prox"]
    rows.sort(key=lambda x: x["pre_score"], reverse=True)
    pool_n = len(rows)
    rows = rows[:max_rows]
    ts.log(f"  · 약세: 하락 추세 템플릿 통과 {breadth['tt_now']}개(20거래일 전 {breadth['tt_20d']}개), "
           f"유동성 통과 {len(pool)}개 → 베이스 확인 {pool_n}개 → 상위 {len(rows)}개")
    # 실적(원본 공시 우선)
    import primary_data as pdx
    funds = {}
    todo = [x["yf"] for x in rows]
    need = [s for s in todo if not app.fund_cache.get(("us", s))]
    if need and not cfg.no_fundamentals:
        primary = bool(pdx.sec_ua())
        cache = ts.Path(getattr(cfg, "cache", "screener_cache"))
        ts.log(f"  · 약세 후보 {len(need)}개 실적 조회 중({'SEC 공시' if primary else '야후 파이낸스'})")
        got = ts.fetch_fundamentals_many(need, fetcher=lambda s: ts.fetch_fund_combined(s, "us", cache, use_yahoo=not primary),
                                         workers=4, budget=300.0, source="SEC 공시" if primary else "야후", stop_on_streak=not primary)
        today = dt.date.today()
        for s, f in got.items():
            app.fund_cache[("us", s)] = (today, f, ts._fund_ok(f), time.time())
    for s in todo:
        hit = app.fund_cache.get(("us", s))
        funds[s] = hit[1] if hit else {}
    try:
        secmap = ts.load_sectors("us", ts.Path(getattr(cfg, "cache", "screener_cache")))
    except Exception:  # noqa: BLE001
        secmap = {}
    states = (S.get("result") or {}).get("states") or app.index_bundle("us")[1]
    st, st_label = market_state_bear(states, cfg)
    fx = app.fx_rate()
    equity = cfg.account / fx
    out = []
    for r in rows:
        sym = r["yf"]
        m = meta.loc[sym]
        f = ts.with_next_earn(funds.get(sym, {}), secmap, m.get("sym", sym), "us")
        out.append(make_bear_row(r, m, f, st, st_label, cfg, equity, fx))
    table = pd.DataFrame(out)
    if not table.empty:
        table = table.sort_values("종합점수", ascending=False).reset_index(drop=True)
        table.insert(0, "순위", range(1, len(table) + 1))
        sec = [ts.sector_of(secmap, x) for x in table["종목"]]
        table["섹터"] = [x[0] for x in sec]
        table["산업"] = [x[1] for x in sec]
        table["업종"] = [ts.industry_of(secmap, {}, x, "us") for x in table["종목"]]
        exp = bear_rules(st)[1]
        ts.allocate_portfolio(table, exp, cfg)
    exp = bear_rules(st)[1]
    rep = [f"[약세 시장 상태] 기준일 {breadth['date']} · {st_label} → 공매도 비중 상한 {exp:g}%",
           f"  하락 추세 템플릿 통과: {breadth['tt_now']}개 / 분석 {breadth['universe']:,}개 (20거래일 전 {breadth['tt_20d']}개, "
           f"{breadth['tt_now'] - breadth['tt_20d']:+d})",
           f"  200일선 아래 종목 비율: {breadth['below200']:.0f}%",
           f"  유동성(주가 ${MIN_PRICE:g}↑·평균 거래량 {MIN_AVG_VOL / 1e3:.0f}K↑) 통과 후보: {pool_n}개 중 상위 {len(table)}개"]
    for x in rep:
        ts.log(x)
    ts.log(f"  · 약세 스캔 {time.time() - t0:.0f}초")
    rows_out = [] if table.empty else table.to_dict("records")
    return {"rows": rows_out, "date": str(breadth["date"]), "source": "방금 스캔", "report": "\n".join(rep),
            "breadth": breadth, "exposure_cap": exp, "side": SIDE,
            "sectors": (S.get("result") or {}).get("sectors"),
            "states": [{"label": v.get("label"), "state": v.get("state"), "dd": v.get("dd"), "ftd": v.get("ftd")} for v in states.values()],
            "_rs_all": last["rs"]}


# ─────────────────────────────── 차트 ───────────────────────────────
def build_chart(app, sym: str, rs_all=None) -> dict:
    """강세 차트 자료(봉·이평·RS선·실적)를 그대로 쓰고, 피벗·손절선·표시·점검·계획만 약세로 바꿉니다."""
    import trend_app as ta
    d = app.build_chart("us", sym)
    meta = app.resolve("us", sym)
    df = app.ohlcv("us", meta)
    cfg = ta.cfg_for("us", app.settings)
    c = df["Close"].astype(float)
    h = df["High"].astype(float).fillna(c) if "High" in df else c
    lo = df["Low"].astype(float).fillna(c) if "Low" in df else c
    v = df["Volume"].astype(float).fillna(0) if "Volume" in df else c * 0
    yb = ts.year_bars("us")
    fr = bear_frames(c, h, lo, yb)
    rs = None
    if rs_all is not None and meta["yf"] in rs_all.index and np.isfinite(rs_all[meta["yf"]]):
        rs = float(rs_all[meta["yf"]])
    r = {"close": float(c.iloc[-1]), "prev_close": float(c.iloc[-2]) if len(c) > 1 else np.nan,
         "hi52": float(fr["hi52"].iloc[-1]), "lo52": float(fr["lo52"].iloc[-1]),
         "ret1m": float(c.iloc[-1] / c.iloc[-(round(yb / 12) + 1)] - 1) if len(c) > round(yb / 12) + 1 else np.nan,
         "bear_ok": bool(fr["bear_ok"].iloc[-1]), "rs": rs}
    for k, ser in fr["bcond"].items():
        r[k] = bool(ser.iloc[-1])
    try:
        states = app.index_bundle("us")[1]
    except Exception:  # noqa: BLE001
        states = {}
    st, st_label = market_state_bear(states, cfg)
    fx = app.fx_rate()
    equity = cfg.account / fx
    hit = app.fund_cache.get(("us", meta["yf"]))
    f = (hit or (None, {}))[1]
    try:
        secmap = ts.load_sectors("us", ta.CACHE)
    except Exception:  # noqa: BLE001
        secmap = {}
    f = ts.with_next_earn(f, secmap, meta.get("sym", ""), "us")
    bm = bear_metrics(c, h, lo, v, cfg)
    plan = None
    r["tt_count"] = sum(int(r[k]) for k in fr["bcond"]) + int(rs is not None and rs <= RS_MAX)
    if bm is not None:
        r.update(bm)
        derive_bear(r, cfg)
        plan = make_bear_row(r, meta, f, st, st_label, cfg, equity, fx)
        plan["섹터"], plan["산업"] = ts.sector_of(secmap, meta.get("sym", ""))
        plan["업종"] = ts.industry_of(secmap, {}, meta.get("sym", ""), "us")
    # ── 차트 시리즈(하방 피벗·위쪽 손절선) ──
    times = [x["time"] for x in d["series"]["candles"] if not x.get("partial")]
    n = len(c)
    off = max(0, n - 320)
    ih, il = _inv(h.values[off:], lo.values[off:])
    bs = ts.base_series(ih, il, cfg.piv_left, cfg.piv_right)
    pad = np.full(off, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        sup = 1.0 / np.r_[pad, bs["pivot"]]
        hi_since = 1.0 / np.r_[pad, bs["low_since"]]
        cl = c.values
        dist = cl / sup - 1
        entry = np.where((dist < 0) & (dist >= -cfg.buy_zone / 100), cl, sup)
        nat = hi_since * (1 + cfg.stop_buffer / 100)
        stop_line = np.maximum(np.minimum(nat, entry * (1 + cfg.max_stop / 100)), entry * (1 + cfg.min_stop / 100))
    for x in bs["contractions"]:
        x["start"] = x["start"] + off if x["start"] >= 0 else -1
        x["trough"] = x["trough"] + off if x["trough"] >= 0 else -1
    b0 = bs["base_start"] + off if bs["base_start"] >= 0 else n
    cur = np.arange(n) >= b0
    ok = fr["bear_ok"].values.astype(bool)
    pr = 4
    d["series"]["pivot"] = ta.series_points(times, np.where(cur, sup, np.nan), pr)
    d["series"]["stop"] = ta.series_points(times, np.where(cur, stop_line, np.nan), pr)
    d["series"]["pivot_ok"] = [bool(k) for k in ok]
    d["series"]["band"] = [{"time": t, "ok": bool(k)} for t, k in zip(times, ok)]
    vavg = v.rolling(50).mean().shift(1).values
    with np.errstate(invalid="ignore", divide="ignore"):
        vr = v.values / vavg
        prev_c = np.r_[np.nan, cl[:-1]]
        prev_s = np.r_[np.nan, sup[:-1]]
        cross = (cl < sup) & (prev_c >= prev_s)
    markers = []
    for i in np.flatnonzero(cross & ok):
        strong = bool(np.isfinite(vr[i]) and vr[i] >= 1 + cfg.breakout_vol / 100)
        if not strong and not cur[i]:
            continue
        markers.append({"time": times[i], "position": "aboveBar", "shape": "arrowDown" if strong else "circle",
                        "text": "이탈" if strong else "", "size": 1 if strong else 0.6, "kind": "brk", "strong": strong, "dn": True})
    contr = bs["contractions"]
    seq_start = int(np.argmax([x["depth"] for x in contr])) if contr else 0
    for k, x in enumerate(contr[seq_start:], 1):
        if x["start"] >= 0:
            markers.append({"time": times[x["start"]], "position": "belowBar", "shape": "arrowUp", "text": f"T{k}", "size": 0.6, "kind": "vcp"})
        if x["trough"] >= 0:
            markers.append({"time": times[x["trough"]], "position": "aboveBar", "shape": "arrowDown",
                            "text": f"+{rally_pct(x['depth']) * 100:.0f}%", "size": 0.6, "kind": "vcp"})
    markers.sort(key=lambda m: m["time"])
    d["markers"] = markers

    def pct(x):
        return None if x is None or not np.isfinite(x) else round(float(x) * 100, 1)
    d["checks"] = [{"k": CHECK_NAMES[i], "ok": r[f"b{i + 1}"]} for i in range(7)]
    d["checks"][5]["v"] = pct(r["close"] / r["hi52"] - 1) if r["hi52"] else None
    d["checks"][6]["v"] = pct(r["close"] / r["lo52"] - 1) if r["lo52"] else None
    d["checks"].append({"k": f"상대강도 RS {RS_MAX} 이하", "ok": bool(rs is not None and rs <= RS_MAX), "rs": rs, "src": "유니버스 순위"})
    d["tt_count"] = r["tt_count"]
    d["price_ok"] = r["bear_ok"]
    d["rs"] = dict(d["rs"], rating=rs, src="유니버스 순위")
    d["plan"] = plan
    d["contractions"] = [round(rally_pct(x["depth"]) * 100, 1) for x in contr[seq_start:]]
    sl = d["state"]["list"]
    for x in sl:
        x["mult"] = bear_rules(x.get("state", ""))[0]
    d["state"] = {"state": st, "label": st_label, "list": sl, "exposure_cap": bear_rules(st)[1]}
    d["holding"] = None
    d["market"] = "ub"
    d["side"] = SIDE
    return d
