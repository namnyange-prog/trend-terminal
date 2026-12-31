# -*- coding: utf-8 -*-
"""MSTR 몫(미국 주식, 통합증거금) 시험 — 가짜 증권사·가짜 시계. python tests/test_mstr.py"""
import datetime as dt
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_kis import A, make, plan_file           # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tt-mstr-"))
FAIL = []
W3 = {"KR": 0.7, "NDX": 0.15, "MSTR": 0.15}
ETFS = {"NDX": ["133690", "TIGER 미국나스닥100"], "BOND": ["153130", "KODEX 단기채권"], "GOLD": ["411060", "ACE KRX금현물"]}


def check(name, ok, info=""):
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({info})" if info and not ok else ""), flush=True)
    if not ok:
        FAIL.append(name)


def setup(name, f, asof="2026-12-16", clock_t=dt.datetime(2026, 12, 18, 0, 30)):
    clock = [clock_t.replace(tzinfo=A.KST)]
    tr, msgs = make(str(TMP / name), clock)
    plan = {"asof": "2026-12-17", "next": "2026-12-18", "ddm": 1.0, "kr_idle": "BOND", "weights": W3, "etf": ETFS, "fund": {"key": True},
            "names": {}, "orders": [], "backups": [], "positions": [],
            "mstr": {"asof": asof, "close_usd": 300.0, "krw": 420000, "f": f, "band": 0.10, "up": f > 0, "sym": "MSTR"}}
    plan_file(tr, "2026-12-17", plan)
    tr.weights(plan)
    return tr, msgs, clock


def total(tr):
    return tr.account()["managed"]


print("\n[MSTR 몫]")
tr, msgs, clock = setup("m1", 0.9)
F = tr.kis
F.hold["153130"] = 200; F.cash -= 200 * 110000                    # 단기채 2,200만 + 현금 7,800만
t0 = total(tr)
check("미국 작업 시각(한국 00:30 = 미국 10:30)", tr.us_due() == dt.date(2026, 12, 17), str(tr.us_due()))
tr.job_us(tr.us_due())
want = int(0.9 * 0.15 * t0 / (300 * 1400))
check("신호 켜짐(f=0.9) → 몫의 90%만큼 MSTR 매수", F.us_hold == want, f"{F.us_hold} vs {want}")
t1 = total(tr)
check("산 뒤에도 총자산이 그대로(원화 → MSTR, 이중 계산 없음)", abs(t1 - t0) < 1, f"{t0:,.0f} → {t1:,.0f}")
n0 = len(F.us_orders)
tr.S.st["us_jobs"] = {}
tr.job_us(dt.date(2026, 12, 17))
check("다시 돌려도 목표 근처면 새 주문 없음", len(F.us_orders) == n0)
check("같은 밤 끝난 작업은 다시 안 돎", tr.us_due() is None)

# 신호 꺼짐 → 전량 매도, 판 돈은 달러로 남고 총자산에 포함
tr2, msgs2, clock2 = setup("m2", 0.0)
F2 = tr2.kis
F2.us_hold = 40; F2.cash -= 40 * 300 * 1400
t0 = total(tr2)
tr2.job_us(tr2.us_due())
check("신호 꺼짐(200일선 아래) → MSTR 전량 매도", F2.us_hold == 0 and F2.usd == 40 * 300)
check("판 돈(달러)도 총자산에 들어감", abs(total(tr2) - t0) < 1)

# 차이가 작으면(10%p 이내) 그대로
tr3, msgs3, _ = setup("m3", 0.95)
F3 = tr3.kis
t0 = total(tr3)
q = int(0.9 * 0.15 * t0 / (300 * 1400)); F3.us_hold = q; F3.cash -= q * 300 * 1400
tr3.job_us(tr3.us_due())
check("몫 안 비율 90% → 목표 95%: 10%p 이내라 매매 없음", not F3.us_orders)

# 오늘 밤 살 돈은 낮에 남겨 둠(단기채를 팔아서라도), 남은 현금 배분에 쓰지 않음
tr4, msgs4, clock4 = setup("m4", 1.0, clock_t=dt.datetime(2026, 12, 18, 9, 10))
F4 = tr4.kis
tr4.S.st["init_done"] = True
F4.hold["153130"] = 880; F4.cash -= 880 * 110000                     # 현금 3,200만만 남김
acct = tr4.account(); res = tr4.us_reserve(acct, tr4.weights(tr4.plan_for(clock4[0].date())))
check("밤에 살 MSTR 대금 계산", abs(res - 0.15 * acct["managed"] * 1.01) < 2, f"{res:,.0f}")
F4.cash = 5_000_000.0                                                   # 현금이 모자라게
tr4.run_job("sweep", tr4._jobs["sweep"])
check("현금이 모자라면 단기채를 팔아 원화 마련", F4.cash >= res * 0.98, f"현금 {F4.cash:,.0f} / 필요 {res:,.0f}")
cash_before = F4.cash
tr4.S.st["jobs"] = {}
tr4.run_job("sweep", tr4._jobs["sweep"])
check("마련한 돈은 남은 현금 배분에 쓰지 않음", F4.cash >= res * 0.98, f"{cash_before:,.0f} → {F4.cash:,.0f}")

# 미국 조회 실패 → 국내는 마지막 값으로 계속, 밤 작업은 다시 시도
tr5, msgs5, _ = setup("m5", 0.9)
F5 = tr5.kis
F5.us_hold = 10
v_ok = total(tr5)
F5.us_fail = True
v_fail = total(tr5)
check("미국 조회가 끊겨도 마지막 값으로 총자산 유지", abs(v_ok - v_fail) < 1)
tr5.step()
check("밤 작업 오류 → 알림, 10분 뒤 다시", any("MSTR 작업 오류" in m for m in msgs5) and tr5.S.st["us_jobs"]["2026-12-17"]["status"] != "done", str(msgs5[-1:]))

# 오래된 판단이면 손대지 않음
tr6, msgs6, _ = setup("m6", 0.9, asof="2026-12-01")
tr6.job_us(tr6.us_due())
check("MSTR 판단이 오래됐으면(5일 넘게) 그대로 둠", not tr6.kis.us_orders and any("오래됨" in m for m in msgs6))

# 미국 장이 아닐 때·휴일·주말엔 안 돎
for t_, why in ((dt.datetime(2026, 12, 18, 14, 0), "한국 낮"), (dt.datetime(2026, 12, 26, 1, 0), "미국 성탄절 다음 날(토)"), (dt.datetime(2026, 12, 26, 0, 30), "미국 12/25 휴장")):
    trx, _, _ = setup("m7" + str(t_.hour) + str(t_.day), 0.9, clock_t=t_)
    check(f"미국 장 아님({why}) → 작업 없음", trx.us_due() is None, str(trx.us_due()))

# 휴장일 라이브러리(holidays)가 없거나 고장 나도 미국 휴장일엔 안 돎(전엔 모든 평일을 장날로 봄)
_saved_hol = sys.modules.get("holidays")
sys.modules["holidays"] = None                     # import holidays → ImportError
try:
    trn, _, _ = setup("m7nolib", 0.9, clock_t=dt.datetime(2026, 12, 26, 1, 0))
    check("휴장일 라이브러리 없이도 성탄절(12/25)엔 미국 작업 없음", trn.us_due() is None, str(trn.us_due()))
    trn2, _, _ = setup("m7nolib2", 0.9, clock_t=dt.datetime(2026, 12, 18, 0, 30))
    check("휴장일 라이브러리 없이도 평일엔 그대로 돎", trn2.us_due() == dt.date(2026, 12, 17), str(trn2.us_due()))
    closed = [dt.date(2027, 3, 26), dt.date(2027, 11, 25), dt.date(2027, 12, 24), dt.date(2027, 7, 5), dt.date(2028, 1, 17)]
    check("라이브러리 없을 때 성금요일·추수감사절·대체 휴장도 앎", all(not trn.us_open_day(d) for d in closed), str([d for d in closed if trn.us_open_day(d)]))
    check("1/1이 토요일이면 전해 12/31은 장날", trn.us_open_day(dt.date(2021, 12, 31)))
finally:
    if _saved_hol is None:
        sys.modules.pop("holidays", None)
    else:
        sys.modules["holidays"] = _saved_hol

# 미국 장이 13:00(현지)에 일찍 끝나는 날(12/24 등): 그 뒤에는 주문을 내지 않음
for t_, want_, why in ((dt.datetime(2026, 12, 25, 0, 5), dt.date(2026, 12, 24), "12/24 10:05 → 함"), (dt.datetime(2026, 12, 25, 3, 5), None, "12/24 13:05 → 이미 끝남"),
                       (dt.datetime(2026, 12, 24, 3, 5), dt.date(2026, 12, 23), "12/23 13:05 → 보통 날이라 함"),
                       (dt.datetime(2027, 11, 27, 3, 5), None, "추수감사절 다음 날 13:05 → 이미 끝남")):
    trx, _, _ = setup(f"m7h{t_:%m%d%H}", 0.9, clock_t=t_)
    check(f"일찍 끝나는 날(현지 {why})", trx.us_due() == want_, str(trx.us_due()))
check("일찍 끝나는 날 고르기(추수감사절 다음 날)", [d for d in (dt.date(y, 11, 1) + dt.timedelta(days=i) for y in (2026, 2027, 2028, 2029) for i in range(30))
                                                if A.Trader.us_half_day(d)] == [dt.date(2026, 11, 27), dt.date(2027, 11, 26), dt.date(2028, 11, 24), dt.date(2029, 11, 23)])

# 다시 시작: 남아 있던 MSTR 주문은 먼저 취소하고 다시 계산
tr8, _, _ = setup("m8", 0.9)
F8 = tr8.kis
F8.us_fillable = False
tr8.job_us(tr8.us_due())
F8.us_fillable = True
left_before = sum(o["left"] for o in F8.us_orders)
tr8.S.st["us_jobs"] = {}
tr8.job_us(dt.date(2026, 12, 17))
check("남은 주문 취소 후 새로 사서 두 번 사지 않음", F8.us_hold <= int(0.9 * 0.15 * 100_000_000 / (300 * 1400)) + 1, f"{F8.us_hold}")

# 통합증거금이 없으면(원화로 못 삼) 알림만
tr9, msgs9, _ = setup("m9", 0.9)
tr9.kis.margin = False
tr9.job_us(tr9.us_due())
check("원화로 살 수 없으면(통합증거금 미신청) 알림만", tr9.kis.us_hold == 0 and any("통합증거금" in m for m in msgs9))

# 처음 시작이 장 중(13:30)이어도 바로 첫 배분: 단기채(한국 쉬는 돈 + MSTR 몫) ≈ 84% 한 번에, 나스닥 15%
trA, msgsA, clA = setup("mA", 0.0, clock_t=dt.datetime(2026, 12, 18, 13, 30))
trA.S.st["init_done"] = False
for _ in range(3):
    trA.step(); clA[0] += dt.timedelta(minutes=2)
FA = trA.kis
bond = FA.hold.get("153130", 0) * FA.px["153130"] / 1e8
ndx = FA.hold.get("133690", 0) * FA.px["133690"] / 1e8
check("장 중에 시작해도 첫 배분을 바로 함(단기채 약 84%·나스닥 약 15%)", 0.80 < bond < 0.86 and 0.13 < ndx < 0.16 and trA.S.st["init_done"], f"단기채 {bond:.2f} 나스닥 {ndx:.2f}")
trB, _, clB = setup("mB", 0.0, clock_t=dt.datetime(2026, 12, 18, 15, 10))
trB.S.st["init_done"] = False
trB.step()
check("마감 25분 전이 지나면 첫 배분은 다음 개장일로", not trB.kis.hold and not trB.S.st["init_done"])

# 멈춤 중: 규칙 매도(200일선 아래 → 전량)는 하고, 매수·비율 맞춤은 쉼(국내 손절·규칙 매도와 같음)
trH, msgsH, _ = setup("mH", 0.0)
FH = trH.kis
FH.us_hold = 40; FH.cash -= 40 * 300 * 1400
trH.S.st["halt"], trH.S.st["halt_reason"] = True, "시험"
check("멈춤 중에도 밤 작업 시각은 잡힘(규칙 매도용)", trH.us_due() == dt.date(2026, 12, 17), str(trH.us_due()))
trH.job_us(trH.us_due())
check("멈춤 중 신호 꺼짐 → MSTR 전량 매도", FH.us_hold == 0, f"{FH.us_hold}")
trH2, _, _ = setup("mH2", 0.9)
trH2.S.st["halt"], trH2.S.st["halt_reason"] = True, "시험"
trH2.job_us(trH2.us_due())
check("멈춤 중 신호 켜짐 → 새로 사지 않음", trH2.kis.us_hold == 0 and not trH2.kis.us_orders, f"{trH2.kis.us_orders}")
check("멈춤 중 쉰 밤 작업은 끝난 것으로(다시 안 돎)", trH2.us_due() is None)

# 낸 주문이 주문 목록에 안 보임 → 그 밤은 더 내지 않음(체결 여부를 모르는 채로 두 번 사지 않게)
trL, msgsL, _ = setup("mL", 0.9)
FL = trL.kis
FL.us_fillable = False; FL.us_hidden = True
trL.job_us(trL.us_due())
check("주문이 안 보이면 1건만 내고 멈춤", len(FL.us_orders) == 1, f"{len(FL.us_orders)}건")
check("그 밤 작업은 끝남(10분 뒤 다시 안 냄) + 알림", trL.us_due() is None and any("확인하지 못함" in m for m in msgsL), str(msgsL[-1:]))

# 미체결 취소가 확인 안 됨 → 더 내지 않음
trC, msgsC, _ = setup("mC", 0.9)
FC = trC.kis
FC.us_fillable = False; FC.us_cancel_stuck = True
trC.job_us(trC.us_due())
check("취소가 확인 안 되면 새 주문 안 냄", len(FC.us_orders) == 1, f"{len(FC.us_orders)}건")
check("취소 확인 안 됨 알림", any("취소가 확인되지 않음" in m for m in msgsC), str(msgsC[-1:]))

# 정상: 체결이 안 되면 3번(0.5%·1%·2% 위) 다시 내고, 남은 건 10분 뒤 다시
trN, _, _ = setup("mN", 0.9)
FN = trN.kis
FN.us_fillable = False
trN.job_us(trN.us_due())
check("체결 안 되면 그 밤 3번까지 다시 냄(앞 주문은 취소됨)", len(FN.us_orders) == 3 and all(o["left"] == 0 for o in FN.us_orders), f"{len(FN.us_orders)}")
check("남은 수량은 10분 뒤 다시", trN.S.st["us_jobs"]["2026-12-17"]["status"] == "")

# 일부 체결 + 취소가 닿기 직전 더 체결 → 그 몫까지 세어 목표보다 더 사지 않음
trP, _, _ = setup("mP", 0.9)
FP = trP.kis
FP.us_partial = 10; FP.us_fill_on_cancel = 5
goal = int(0.9 * 0.15 * total(trP) / (300 * 1400))
trP.job_us(trP.us_due())
check("취소 직전 체결분까지 세어 목표 수량을 넘겨 사지 않음", FP.us_hold == goal, f"{FP.us_hold}주 vs 목표 {goal}주 · 주문 {[o['qty'] for o in FP.us_orders]}")
trS, _, _ = setup("mS", 0.0)
FS = trS.kis
FS.us_hold = 40; FS.cash -= 40 * 300 * 1400
FS.us_partial = 10; FS.us_fill_on_cancel = 5
trS.job_us(trS.us_due())
check("전량 매도도 일부 체결·취소 직전 체결이 섞여도 다 팖(더 팔려다 거절 없음)", FS.us_hold == 0 and all(o["qty"] <= 40 for o in FS.us_orders), f"남은 {FS.us_hold}주 · 주문 {[o['qty'] for o in FS.us_orders]}")

# MSTR 판단 계산(시세 받기와 분리): 미국 장중 봉은 쓰지 않음, 서머타임, 잘못된 환율
import numpy as np, pandas as pd   # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import live as LV                   # noqa: E402
days = pd.bdate_range("2025-09-01", "2026-12-18")
mu = pd.Series(np.linspace(100, 300, len(days)), index=days)
fxs = pd.Series(1400.0, index=days)
mu.iloc[-1] = 10.0                                                       # 12-18(금) 장중 값이 폭락처럼 보임
KSTZ = dt.timezone(dt.timedelta(hours=9))
s1 = LV.mstr_signal(mu, fxs, dt.datetime(2026, 12, 18, 18, 30, tzinfo=KSTZ))   # 한국 18:30 = 미국 04:30(장 전)
check("미국 장 전: 전날(12-17) 종가로 판단", s1["asof"] == "2026-12-17" and s1["up"], str(s1["asof"]))
s2 = LV.mstr_signal(mu, fxs, dt.datetime(2026, 12, 19, 1, 0, tzinfo=KSTZ))     # 한국 01:00 = 미국 11:00(장중)
check("미국 장중에 계산해도 장중 봉은 안 씀", s2["asof"] == "2026-12-17", str(s2["asof"]))
s3 = LV.mstr_signal(mu, fxs, dt.datetime(2026, 12, 19, 7, 0, tzinfo=KSTZ))     # 한국 07:00 = 미국 17:00(마감 뒤)
check("미국 장 마감 뒤: 그날 종가로 판단", s3["asof"] == "2026-12-18" and not s3["up"], str(s3))
s4 = LV.mstr_signal(mu.loc[:"2026-07-10"], fxs, dt.datetime(2026, 7, 11, 5, 30, tzinfo=KSTZ))   # 여름: 한국 05:30 = 미국 16:30(마감 뒤)
check("서머타임: 마감 뒤 시각을 맞게 계산", s4["asof"] == "2026-07-10", str(s4["asof"]))
fx_bad = fxs.copy(); fx_bad.loc["2026-12-17"] = 0.0
s5 = LV.mstr_signal(mu, fx_bad, dt.datetime(2026, 12, 18, 18, 30, tzinfo=KSTZ))
check("환율 0(잘못된 값)은 전날 환율로 대신", s5["asof"] == "2026-12-17" and s5["krw"] > 0, str(s5))

# 월말(다음 거래일이 새 달) 알림 문구: MSTR 몫이 ETF 표에 없어 KeyError로 멈추고 계획 파일도 못 만들던 문제(12-30 종가 → 01-04)
mplan = {"asof": "2026-12-30", "live_start": "2026-12-21", "since": 0.0, "ytd": 0.0, "market": {"KOSPI": "상승", "KOSDAQ": "조정"},
         "ddm_parts": {}, "ddm": 1.0, "slots": 6, "bs": 0.6, "orders": [], "backups": [], "skipped": [], "positions": [], "kr_idle": "BOND", "cash_w": 100.0,
         "mstr": {"asof": "2026-12-29", "close_usd": 300.0, "up": True, "gap": 0.1, "vol60": 0.7, "f": 1.0}}
try:
    mm = LV.build_message(mplan, {}, dt.date(2027, 1, 4), True, None, None)
    check("월말 리밸런싱 알림 문구가 MSTR 몫까지 만들어짐", "MSTR" in mm and "133690" in mm and "월초 리밸런싱(내일)" in mm, mm[-300:])
except Exception as e:  # noqa: BLE001
    check("월말 리밸런싱 알림 문구가 MSTR 몫까지 만들어짐", False, repr(e))

print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
