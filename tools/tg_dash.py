# -*- coding: utf-8 -*-
"""텔레그램 대시보드: 봇 대화창 안의 메시지 한 장을 '창'처럼 씁니다.

아래 단추(인라인 키보드)를 누르면 같은 메시지가 그 화면으로 바뀝니다(메시지 편집 — 대화창에 글이 쌓이지 않음).
  📊 요약 · 💼 보유 · 📈 손익 · 🧾 주문 · 🗓 신호·계획 · ⚠ 오류 · ⚙ 설정 · 🔄 새로고침 · ⏸ 멈춤 / ▶ 재개(확인 단계)

이 파일은 화면 글과 단추만 만듭니다(순수 함수 — 시험하기 쉽게). 자료 모으기·단추 처리·보내기는 tools/autotrade.py의 Trader가 합니다.
화면에는 키·계좌번호·토큰을 넣지 않습니다(계좌는 끝 4자리로 만든 기록 폴더 이름만).
"""
from __future__ import annotations

import datetime as dt
import math

VIEWS = ("home", "hold", "pnl", "orders", "plan", "errors", "config")
TITLE = {"home": "📊 요약", "hold": "💼 보유", "pnl": "📈 손익", "orders": "🧾 주문", "plan": "🗓 신호·계획", "errors": "⚠ 오류", "config": "⚙ 설정"}
JOB_KO = {"preopen": "장전 매도·자금", "catchup": "장전 보충", "buys": "매수", "cancel": "미체결 정리", "sweep": "남은 현금 배분",
          "rebalance": "리밸런싱", "sweep_pm": "마감 전 배분", "close": "마감 보고"}
SPARK = "▁▂▃▄▅▆▇█"
CONFIRM_SEC = 90          # 멈춤·재개 확인 단추의 유효 시간(초) — 오래된 화면의 단추를 잘못 눌러도 실행되지 않게


def won(v) -> str:
    """원화를 짧게: 1억 2,345만 / 2,345만 / 12,345원."""
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return "-"
    s = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1e8:
        return f"{s}{int(v // 1e8)}억 {int(v % 1e8 // 1e4):,}만"
    if v >= 1e4:
        return f"{s}{v / 1e4:,.0f}만"
    return f"{s}{v:,.0f}원"


def pct(v, sign: bool = True) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    return f"{v * 100:+.2f}%" if sign else f"{v * 100:.1f}%"


def spark(vals: list) -> str:
    vals = [float(x) for x in vals if x]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    if hi - lo <= 0:
        return SPARK[3] * len(vals)
    return "".join(SPARK[min(len(SPARK) - 1, int((x - lo) / (hi - lo) * (len(SPARK) - 1) + 0.5))] for x in vals)


def keyboard(view: str, halt: bool, confirm: str = "", nonce: str = "") -> dict:
    """화면 아래 단추. confirm = 'halt'|'resume'이면 확인 단추만."""
    if confirm:
        ok = "⏸ 멈춤 확정" if confirm == "halt" else "▶ 재개 확정"
        return {"inline_keyboard": [[{"text": ok, "callback_data": f"do:{confirm}:{nonce}"}, {"text": "취소", "callback_data": "v:home"}]]}

    def b(v):
        t = TITLE[v]
        return {"text": ("• " + t) if v == view else t, "callback_data": f"v:{v}"}
    ctl = {"text": "▶ 매매 재개", "callback_data": "ask:resume"} if halt else {"text": "⏸ 매매 멈춤", "callback_data": "ask:halt"}
    return {"inline_keyboard": [[b("home"), b("hold"), b("pnl")], [b("orders"), b("plan"), b("errors")],
                                [b("config"), {"text": "🔄 새로고침", "callback_data": f"r:{view}"}, ctl]]}


def _head(S: dict, name: str) -> list[str]:
    env = "🧪 모의투자" if S.get("env") == "paper" else "💰 실전"
    st = f"⏸ 멈춤({S.get('halt_reason') or '-'})" if S.get("halt") else "▶ 작동 중"
    return [f"📟 자동매매 대시보드 · {name}", f"{env} · {st}"]


def _foot(S: dict) -> str:
    snap_t = (S.get("snap") or {}).get("t", "")
    return f"\n갱신 {S.get('now', '')[5:16].replace('T', ' ')}" + (f" · 잔고 {snap_t[11:16]} 기준" if snap_t else " · 잔고 아직 없음")


def view_home(S: dict) -> str:
    L = _head(S, "요약")
    sess = S.get("session")
    if S.get("is_open") and sess:
        L.append(f"장: 개장일 {sess[0]}~{sess[1]}" + (f" · 다음 작업 {JOB_KO.get(S['next']['name'], S['next']['name'])} {S['next']['t']}" if S.get("next") else " · 오늘 작업 끝"))
    else:
        L.append("장: 휴장(주말·공휴일)" if S.get("is_open") is False else "장: 확인 중")
    snap = S.get("snap") or {}
    tot = snap.get("managed")
    if tot:
        today = S.get("today", "")
        ser = sorted((k, float(v)) for k, v in (S.get("eq_hist") or {}).items() if v and k < today) + [(today, float(tot))]
        P = pnl(ser, S.get("flows") or [])
        L.append(f"관리 자산 {won(tot)}" + (f" (전 거래일 대비 {pct(P['day_pct'])})" if "day_pct" in P else ""))
        L.append(f"현금(D+2) {won(snap.get('cash_d2'))}" + (f" · 직접 산 종목 {won(snap.get('other'))}(관리 밖)" if (snap.get("other") or 0) > 0 else ""))
    else:
        L.append("관리 자산: 아직 잔고 조회 전(🔄 새로고침)")
    H = snap.get("holdings") or {}
    n_st = sum(1 for h in H.values() if h.get("kind") == "stock")
    n_etf = sum(1 for h in H.values() if h.get("kind") == "etf")
    us = H.get("MSTR")
    L.append(f"보유: 한국 주식 {n_st}종목 · ETF {n_etf}개" + (f" · MSTR {us['qty']}주" if us else ""))
    J = S.get("journal") or []
    sent = [r for r in J if r.get("ok") is True]
    bad = [r for r in J if r.get("ok") is False and not r.get("unsure")]
    L.append(f"오늘 주문 {len(sent)}건" + (f" · 실패 {len(bad)}건" if bad else "") + (f" · 꼭 팔 목록 {len(S.get('must_sell') or {})}개" if S.get("must_sell") else ""))
    jobs = S.get("jobs") or {}
    if jobs:
        mark = {"done": "✓", "run": "…", "fail": "✗"}
        L.append("작업: " + " ".join(f"{mark.get(v, '·')}{JOB_KO.get(k, k)}" for k, v in jobs.items() if k in JOB_KO))
    if S.get("err"):
        L.append(f"⚠ 연속 작업 오류 {S['err']}번(5번이면 자동 멈춤)")
    if S.get("alive") is False:
        L.append("⚠ 실행기 응답이 늦음(주 작업이 오래 걸리는 중일 수 있음)")
    return "\n".join(L) + _foot(S)


def view_hold(S: dict) -> str:
    L = _head(S, "보유")
    snap = S.get("snap") or {}
    H = snap.get("holdings") or {}
    tot = snap.get("managed") or 0
    owned = S.get("owned") or {}
    must = S.get("must_sell") or {}
    stocks = [(c, h) for c, h in H.items() if h.get("kind") == "stock"]
    if stocks:
        L.append("한국 주식(손절 감시 중)")
        for c, h in sorted(stocks, key=lambda x: -x[1].get("value", 0)):
            r = (h["price"] / h["avg"] - 1) if h.get("avg") else None
            stop = h.get("stop") or (owned.get(c) or {}).get("stop")
            gap = (h["price"] / stop - 1) if stop and h.get("price") else None
            L.append(f"• {h.get('name', c)} {h['qty']}주 {pct(r)} · {won(h.get('value'))}" + (f"({pct(h['value'] / tot, False)})" if tot else ""))
            L.append(f"   손절 {stop:,.0f}" + (f" · 여유 {pct(gap, False)}" if gap is not None else "") + (f" · 산 날 {h['since']}" if h.get("since") else "")
                     + (f" · 🛑 매도 중({must[c]['why']})" if c in must else "") if stop else "   손절가 없음")
    else:
        L.append("한국 주식: 없음")
    etfs = [(c, h) for c, h in H.items() if h.get("kind") in ("etf", "us")]
    if etfs:
        L.append("ETF·미국")
        for c, h in sorted(etfs, key=lambda x: -x[1].get("value", 0)):
            L.append(f"• {h.get('name', c)}" + (f" {h['qty']}주" if h.get("qty") else "") + f" · {won(h.get('value'))}"
                     + (f"({pct(h['value'] / tot, False)})" if tot else ""))
    other = [(c, h) for c, h in H.items() if h.get("kind") == "other"]
    if other:
        L.append(f"직접 산 종목 {len(other)}개(자동매매가 건드리지 않음): " + ", ".join(h.get("name", c) for c, h in other[:6]))
    pend = S.get("pending") or {}
    if pend:
        L.append("오늘 매수 주문 정리 중: " + ", ".join(p.get("name", c) for c, p in pend.items()))
    return "\n".join(L) + _foot(S)


def pnl(series: list, flows: list) -> dict:
    """입출금을 뺀 시간 가중 수익(웹 터미널 tools/dashboard.py의 pnl과 같은 식). series = [(날짜, 관리 자산)] 오름차순."""
    fl: dict = {}
    for f in flows or []:
        try:
            fl[str(f["d"])] = fl.get(str(f["d"]), 0.0) + float(f["amount"])
        except (KeyError, TypeError, ValueError):
            continue
    idx, peak, mdd, pts = 1.0, 1.0, 0.0, []
    for i, (d, v) in enumerate(series):
        if i > 0 and series[i - 1][1] > 0:
            idx *= (v - fl.get(d, 0.0)) / series[i - 1][1]
        peak = max(peak, idx)
        mdd = min(mdd, idx / peak - 1)
        pts.append((d, idx))
    out = {"twr": idx - 1 if pts else 0.0, "mdd": mdd, "dd_now": (idx / peak - 1) if pts else 0.0, "idx": pts}
    if len(series) >= 2:
        d1, v1 = series[-1]
        v0 = series[-2][1]
        out["day"] = v1 - v0 - fl.get(d1, 0.0)
        out["day_pct"] = (v1 - fl.get(d1, 0.0)) / v0 - 1 if v0 else 0.0
        for key, st in (("mtd", d1[:7]), ("ytd", d1[:4])):
            base = next((x for x in reversed(pts) if x[0] < st), pts[0])
            out[key] = pts[-1][1] / base[1] - 1
    return out


def view_pnl(S: dict) -> str:
    L = _head(S, "손익")
    series = sorted((k, float(v)) for k, v in (S.get("eq_hist") or {}).items() if v)
    snap = S.get("snap") or {}
    today = S.get("today", "")
    if snap.get("managed") and str(snap.get("t", ""))[:10] == today:
        series = [x for x in series if x[0] != today] + [(today, float(snap["managed"]))]
    if not series:
        return "\n".join(L + ["아직 기록이 없습니다(첫 마감 보고 뒤부터 쌓임)."]) + _foot(S)
    P = pnl(series, S.get("flows") or [])
    L.append(f"관리 자산 {won(series[-1][1])}")
    if "day" in P:
        L.append(f"  오늘(전 거래일 대비) {won(P['day'])} · {pct(P['day_pct'])}")
        L.append(f"  이번 달 {pct(P['mtd'])} · 올해 {pct(P['ytd'])}")
    L.append(f"  {series[0][0]}부터 누적 {pct(P['twr'])}(입출금 뺌) · 기록상 최대 낙폭 {pct(P['mdd'])} · 지금 고점 대비 {pct(P['dd_now'])}")
    sp = spark([v for _, v in P["idx"][-20:]])
    if sp:
        L.append(f"최근 {min(20, len(P['idx']))}거래일 {sp}")
    intra = S.get("intraday") or []
    if len(intra) >= 2 and intra[0].get("v"):
        L.append(f"오늘 장중 {intra[0]['t']}→{intra[-1]['t']} {pct(intra[-1]['v'] / intra[0]['v'] - 1)} {spark([x['v'] for x in intra][-30:])}")
    H = snap.get("holdings") or {}
    st = [(h.get("name", c), (h["price"] / h["avg"] - 1) if h.get("avg") else None, (h["price"] - h["avg"]) * h["qty"] if h.get("avg") else None)
          for c, h in H.items() if h.get("kind") == "stock"]
    if st:
        L.append("보유 종목 평가 손익")
        for n, r, a in sorted(st, key=lambda x: -(x[2] or 0)):
            L.append(f"• {n} {pct(r)} ({won(a)})")
    return "\n".join(L) + _foot(S)


def view_orders(S: dict) -> str:
    L = _head(S, "오늘 주문")
    J = [r for r in (S.get("journal") or []) if "ok" in r]
    if not J:
        L.append("오늘 낸 주문이 없습니다.")
    nm = S.get("names") or {}
    for r in J[-15:]:
        side = "매수" if r.get("side") == "buy" else "매도"
        who = nm.get(r.get("code"), r.get("name") or r.get("code"))
        px = "시장가" if r.get("market") else (f"{float(r.get('price') or 0):,.0f}" if r.get("price") else "-")
        mark = "✅" if r.get("ok") else ("❔" if r.get("unsure") else "❌")
        why = str(r.get("why", "")).split("#")[0]
        L.append(f"{mark} {str(r.get('t', ''))[11:16]} {side} {who} {r.get('qty')}주 {px}" + (f" · {why}" if why else "")
                 + (" · 끊겼다 찾음" if r.get("recovered") else "") + (f" · {str(r.get('err', ''))[:40]}" if not r.get("ok") and r.get("err") else ""))
    fills = S.get("fills") or []
    if fills:
        L.append("체결: " + ", ".join(f"{'매수' if f['side'] == 'buy' else '매도'} {nm.get(f['code'], f['code'])} {f['filled']}주" for f in fills[:8]))
    if len(J) > 15:
        L.append(f"(앞의 {len(J) - 15}건 생략)")
    return "\n".join(L) + _foot(S)


def view_plan(S: dict) -> str:
    L = _head(S, "신호·계획")
    p = S.get("plan")
    if not p:
        return "\n".join(L + ["아직 계획이 없습니다(장 마감 50분 뒤부터 만듦)."]) + _foot(S)
    nm = p.get("names", {})
    w = p.get("weights") or {}
    L.append(f"{p.get('asof')} 종가 기준 · 다음 거래일 주문")
    for o in p.get("orders") or []:
        L.append(f"• 매수 {nm.get(o['sym'], o['sym'])} 등급 {o.get('g', '-')} · 지정가 {o['limit']:,.0f} · 손절 {o['stop']:,.0f} · 관리 자산의 {o['w'] * w.get('KR', 0.7):.1f}%")
    if p.get("backups"):
        L.append(f"• 예비 {len(p['backups'])}개(위 매수가 시가 조건으로 빠질 때만)")
    for x in p.get("positions") or []:
        if x.get("exit"):
            L.append(f"• 매도 {nm.get(x['sym'], x['sym'])}: {x['exit']}")
    if not p.get("orders") and not any(x.get("exit") for x in p.get("positions") or []):
        L.append("• 한국 주식 신호 없음")
    L.append(f"쉬는 돈: {'금 ETF' if p.get('kr_idle') == 'GOLD' else '단기채 ETF'} · 새 진입 크기 ×{p.get('ddm', 1):g}"
             + (" · 월초 리밸런싱" if p.get("rebalance") else ""))
    m = p.get("mstr")
    if m:
        L.append(f"MSTR: 몫 안 목표 {float(m.get('f', 0)) * 100:.0f}% ({m.get('asof', '')} 미국 종가 기준, 10%p 넘게 틀어지면 밤에 맞춤)")
    if w:
        L.append("비중: " + " · ".join(f"{ {'KR': '한국 돌파', 'NDX': '나스닥100', 'MSTR': 'MSTR'}.get(k, k)} {v * 100:.0f}%" for k, v in w.items()))
    return "\n".join(L) + _foot(S)


def view_errors(S: dict) -> str:
    L = _head(S, "오류·경고")
    E = S.get("errors") or []
    if not E:
        L.append("오늘 기록된 오류·경고가 없습니다.")
    for e in E[-12:]:
        L.append("• " + e[:160])
    if S.get("err"):
        L.append(f"연속 작업 오류 {S['err']}번(5번이면 자동 멈춤, 손절 감시는 계속)")
    return "\n".join(L) + _foot(S)


def view_config(S: dict) -> str:
    L = _head(S, "설정")
    c = S.get("cfg") or {}
    L.append(f"모드: {'모의투자' if S.get('env') == 'paper' else '실전'} · 기록 폴더 {c.get('folder', '-')}")
    L.append(f"버전: {c.get('version') or '-'} · 장부 시작일 {S.get('live_start') or '-'} · 첫 배분 {'끝남' if S.get('init_done') else '아직'}")
    w = c.get("weights") or {}
    L.append("비중: " + " · ".join(f"{k} {v * 100:.0f}%" for k, v in w.items()))
    L.append(f"한도: 종목 하나 {c.get('max_stock', 0) * 100:.0f}% · ETF 주문 하나 {c.get('max_etf', 0) * 100:.0f}% · 하루 주문 {c.get('max_orders')}건")
    L.append(f"손절 감시 간격 약 {c.get('mon_gap')}초 · 살아 있음 알림 {'켜짐' if c.get('heartbeat') else '꺼짐'} · DART 키 {'있음' if c.get('dart') else '없음'}")
    sch = c.get("schedule") or []
    if sch:
        L.append("오늘 작업 시각: " + " · ".join(f"{JOB_KO.get(n, n)} {t}" for n, t in sch))
    L.append("텔레그램 명령: /대시보드 /상태 /계획 /멈춤 /재개")
    L.append("키·계좌·비중 바꾸기는 PC의 자동매매 터미널 [연결·설정]에서 합니다.")
    return "\n".join(L) + _foot(S)


RENDER = {"home": view_home, "hold": view_hold, "pnl": view_pnl, "orders": view_orders, "plan": view_plan, "errors": view_errors, "config": view_config}


def render(view: str, S: dict) -> tuple[str, dict]:
    view = view if view in RENDER else "home"
    txt = RENDER[view](S)
    if len(txt) > 3900:                                   # 텔레그램 한 메시지 4,096자
        txt = txt[:3880] + "\n…(길어서 줄임)"
    return txt, keyboard(view, bool(S.get("halt")))


def confirm_text(what: str, S: dict) -> str:
    if what == "halt":
        body = ("신규 매수·리밸런싱·현금 배분을 멈춥니다.\n손절·규칙 매도와 손절 감시는 계속합니다.\n"
                f"{CONFIRM_SEC}초 안에 [⏸ 멈춤 확정]을 눌러 주세요.")
    else:
        body = ("자동매매를 다시 켭니다. 다음 작업 시각부터 계획대로 매수·리밸런싱을 합니다"
                + (" (실전 계좌)" if S.get("env") == "real" else "") + f".\n{CONFIRM_SEC}초 안에 [▶ 재개 확정]을 눌러 주세요.")
    return "\n".join(_head(S, "확인")) + "\n\n" + body


def parse(data: str) -> tuple[str, str, str]:
    """callback_data → (종류, 값, nonce). 종류: v(화면) r(새로고침) ask(확인 요청) do(실행)."""
    p = (data or "").split(":")
    return (p + ["", "", ""])[0], (p + ["", "", ""])[1], (p + ["", "", ""])[2]


def schedule_rows(sched) -> list:
    return [(n, t0.strftime("%H:%M")) for n, t0, _ in sched if n in JOB_KO]


def is_today(ts: str, d: dt.date) -> bool:
    return str(ts).startswith(str(d))
