# -*- coding: utf-8 -*-
"""모의투자처럼 조금씩만 체결될 때: 첫 배분·10분마다 채우기·멈춤/재개·다시 시작 — 목표 비중으로 수렴하고 두 번 사지 않는지. python tests/test_fill.py"""
import datetime as dt
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_kis import A, FakeKIS, make, plan_file   # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tt-fill-"))
FAIL = []
W3 = {"KR": 0.7, "NDX": 0.15, "MSTR": 0.15}
ETFS = {"NDX": ["133690", "TIGER 미국나스닥100"], "BOND": ["153130", "KODEX 단기채권"], "GOLD": ["411060", "ACE KRX금현물"]}


def check(name, ok, info=""):
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({info})" if info else ""), flush=True)
    if not ok:
        FAIL.append(name)


def setup(name, t, partial=3):
    clock = [t.replace(tzinfo=A.KST)]
    tr, msgs = make(str(TMP / name), clock)
    tr.kis.partial = partial
    tr.kis.cash = 10_000_000.0
    plan = {"asof": "2026-12-17", "next": "2026-12-18", "ddm": 1.0, "kr_idle": "BOND", "weights": W3, "etf": ETFS, "fund": {"key": True},
            "names": {}, "orders": [], "backups": [], "positions": [],
            "mstr": {"asof": "2026-12-17", "close_usd": 300.0, "krw": 420000, "f": 0.0, "band": 0.10, "up": False, "sym": "MSTR"}}
    plan_file(tr, "2026-12-17", plan)
    tr.weights(plan)
    tr.S.st["init_done"] = False
    return tr, msgs, clock


def run(tr, clock, minutes, match=True):
    for _ in range(minutes):
        if match:
            tr.kis.match()
        tr.step()
        clock[0] += dt.timedelta(minutes=1)


def wts(tr):
    F = tr.kis
    v = {c: q * F.px[c] for c, q in F.hold.items() if q}
    tot = sum(v.values()) + F.cash
    return {c: x / tot for c, x in v.items()}, tot


def pending_buy_value(F):
    return sum(o["left"] * o["price"] for o in F.orders if o["side"] == "buy" and o["left"] > 0 and not o["orig"])


print("\n[조금씩 체결(모의투자처럼 한 번에 3주씩)]")
tr, msgs, clock = setup("f1", dt.datetime(2026, 12, 18, 13, 30))
run(tr, clock, 8)
reb = [m for m in msgs if m.startswith("⚖")]
check("첫 배분 알림은 실제 체결 기준(체결 몇 주·남은 몇 주)", bool(reb) and "주 체결" in reb[-1] and "남은" in reb[-1] and "다시 채웁니다" in reb[-1], reb[-1][:120] if reb else "알림 없음")
w0, _ = wts(tr)
run(tr, clock, 60)
w1, tot = wts(tr)
check("한 시간 동안 10분마다 채우기 → 목표(단기채 ≈84%·나스닥 ≈15%)에 가까워짐", w1.get("153130", 0) > 0.80 and w1.get("133690", 0) > 0.13,
      f"처음 {({k: round(v, 2) for k, v in w0.items()})} → {({k: round(v, 2) for k, v in w1.items()})}")
check("넘치게 사지 않음(단기채 ≤ 86%, 현금 ≥ 0)", w1.get("153130", 0) <= 0.86 and tr.kis.cash >= -1, f"현금 {tr.kis.cash:,.0f}")
live = [o for o in tr.kis.orders if o["side"] == "buy" and o["left"] > 0 and not o["orig"]]
check("걸려 있는 매수는 종목마다 최대 1건(취소하고 다시 내므로 쌓이지 않음)", all(sum(1 for o in live if o["code"] == c) <= 1 for c in {o["code"] for o in live}),
      str([(o["code"], o["left"]) for o in live]))

print("\n[멈춤 → 재개]")
tr2, msgs2, clock2 = setup("f2", dt.datetime(2026, 12, 18, 13, 30))
run(tr2, clock2, 8)
tr2.S.st["halt"] = True
n_orders = len(tr2.kis.orders)
run(tr2, clock2, 30, match=False)
check("멈춤 동안에는 새 주문 없음", len(tr2.kis.orders) == n_orders, f"{n_orders} → {len(tr2.kis.orders)}")
tr2.S.st["halt"] = False
run(tr2, clock2, 60)
w2, _ = wts(tr2)
check("재개 뒤 다시 목표로 채움", w2.get("153130", 0) > 0.80 and w2.get("133690", 0) > 0.13, str({k: round(v, 2) for k, v in w2.items()}))

print("\n[중간에 다시 시작(업데이트·재부팅)]")
tr3, msgs3, clock3 = setup("f3", dt.datetime(2026, 12, 18, 13, 30), partial=2)
run(tr3, clock3, 3)                                     # 첫 배분 도중
F3 = tr3.kis
tr4, msgs4 = make(str(TMP / "f3"), clock3)              # 같은 기록 폴더로 새 실행기
tr4.kis = F3
tr4.weights(tr3.plan_for(clock3[0].date()))
run(tr4, clock3, 70)
w4, tot4 = wts(tr4)
check("다시 시작해도 두 번 사지 않고 목표로", w4.get("153130", 0) <= 0.86 and F3.cash >= -1 and w4.get("153130", 0) > 0.80,
      f"{({k: round(v, 2) for k, v in w4.items()})} 현금 {F3.cash:,.0f} 걸린 매수 {pending_buy_value(F3):,.0f}")

print("\n[실전처럼 바로 체결]")
tr5, msgs5, clock5 = setup("f5", dt.datetime(2026, 12, 18, 13, 30), partial=0)
run(tr5, clock5, 8)
w5, _ = wts(tr5)
reb5 = [m for m in msgs5 if m.startswith("⚖")]
check("바로 체결되면 첫 배분에서 끝(알림에 '다시 채움' 없음)", w5.get("153130", 0) > 0.82 and reb5 and "다시 채웁니다" not in reb5[-1], reb5[-1][:120] if reb5 else "")
n5 = len(tr5.kis.orders)
run(tr5, clock5, 40)
check("이미 목표면 10분마다 채우기가 주문을 더 내지 않음", len(tr5.kis.orders) == n5, f"{n5} → {len(tr5.kis.orders)}")

print("\n[아주 조금씩 체결되는 날: 10분마다 채우기가 하루 주문 수 한도를 다 쓰지 않음]")
tr6, msgs6, clock6 = setup("f6", dt.datetime(2026, 12, 18, 9, 0), partial=1)
tr6.kis.cash = 100_000_000.0
run(tr6, clock6, 3)
with tr6.S.lock:                                        # 아침 돌파 매수 등으로 이미 주문을 꽤 낸 날
    tr6.S.st["orders_day"] = {"2026-12-18": tr6.S.st["orders_day"].get("2026-12-18", 0) + 20}
run(tr6, clock6, 380)
n6 = tr6.S.st["orders_day"].get("2026-12-18", 0)
check("채우기는 한도에서 몫을 남기고 멈춤(한도 경고 없음)", n6 <= A.MAX_ORDERS_DAY - A.TOPUP_KEEP + 3 and not any("한도" in m for m in msgs6),
      f"주문 {n6}건 · " + str([m[:60] for m in msgs6 if "한도" in m][:1]))
check("멈춘 뒤에도 마감 전 배분은 주문을 낼 수 있음", n6 < A.MAX_ORDERS_DAY, f"{n6}")

print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
