# -*- coding: utf-8 -*-
"""고장 시험: 증권사 장애·응답 끊김·거절·잔고 오류·프로그램 강제 종료를 무작위로 섞어 하루를 수백 번 돌립니다(가짜 증권사·가짜 시계).

  python tests/test_chaos.py [횟수] [시작 번호]
지켜야 할 것
  1) 팔아야 할 종목(규칙 매도·손절)은 시장에서 팔 수 있는 한 그날 모두 팔린다
  2) 사야 할 종목은 증권사가 개장 5분 안에 한 번이라도 정상이면 산다 · 절대 두 번 사지 않는다
  3) 산 종목은 모두 보유 목록에 있고 손절가가 붙어 있다 · 관계없는 종목은 건드리지 않는다
"""
import datetime as dt
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_kis                                   # noqa: E402
from fake_kis import A, FakeKIS, KISError          # noqa: E402

os.fsync = lambda fd: None
W_ = {"KR": 0.7, "NDX": 0.3}
ETFS = {"NDX": ["133690", "나"], "BOND": ["153130", "단"], "GOLD": ["411060", "금"]}
D = dt.date(2026, 12, 18)


class Crash(BaseException):
    """전원이 나간 것처럼 그 자리에서 죽음(뒷정리 없음)."""


class Broken(FakeKIS):
    """고장 나는 증권사. out: [(시작, 끝)] 완전 장애 구간, p_*: 확률."""

    def __init__(s, clock, rng, sc):
        super().__init__()
        s.ck, s.rng, s.sc, s.late, s.open = clock, rng, sc, {}, True
        s.crash_left = sc["crash"]

    def now(s):
        return s.ck[0]

    def hit(s, kind):
        s.ck[0] += dt.timedelta(seconds=0.1)
        if any(a <= s.now() < b for a, b in s.sc["out"]):
            s.ck[0] += dt.timedelta(seconds=s.rng.choice([1, 8]))
            raise KISError(s.rng.choice(["NET", "RETRY", "502", "TOKEN"]), "장애(시험)")
        if kind != "order" and s.rng.random() < s.sc["p_get"]:
            raise KISError("RETRY", "재시도 초과(시험)")

    def boom(s):
        if s.crash_left > 0 and s.now().time() > dt.time(8, 34) and s.rng.random() < s.sc["p_crash"]:
            s.crash_left -= 1
            raise Crash()

    def renew(s):
        s.hit("get")

    def price(s, c):
        s.hit("get")
        t = s.now().time()
        r = super().price(c)
        r["vol"] = 1000 if t >= dt.time(9, 0) else 0
        if t < dt.time(9, 0):
            r["oprc"] = 0
        return r

    def balance(s):
        s.hit("get")
        b = super().balance()
        if s.rng.random() < s.sc["p_empty"]:
            b = {"holdings": {}, "cash": 0.0, "cash_d2": 0.0, "stocks": 0.0, "total": 0.0}
        return b

    def buyable(s, code="153130", price=0):
        s.hit("get")
        return super().buyable(code, price)

    def fills(s, day=None):
        s.hit("get")
        return [dict(o) for o in s.orders if s.now() >= s.late.get(o["odno"], s.now())]

    def cancel(s, odno, orgno):
        s.hit("get")
        return super().cancel(odno, orgno)

    def order(s, code, side, qty, price=0, market=False):
        s.hit("order")
        s.boom()
        x = s.rng.random()
        if x < s.sc["p_lost"]:                                   # 닿지 못함
            s.ck[0] += dt.timedelta(seconds=8)
            raise KISError("NET", "ReadTimeout(시험)")
        if x < s.sc["p_lost"] + s.sc["p_rate"]:
            raise KISError("EGW00201", "초당 거래건수 초과(시험)")
        have = s.hold.get(code, 0) - sum(o["left"] for o in s.orders if o["code"] == code and o["side"] == "sell" and not o["orig"])
        if side == "sell" and qty > have:
            raise KISError("APBK0400", "주문 가능한 수량을 초과했습니다")
        if side == "buy" and qty * (price or s.px[code]) > FakeKIS.buyable(s) + 1:
            raise KISError("APBK0952", "주문가능금액을 초과했습니다")
        pre = s.now().time() < dt.time(9, 0)
        if pre:
            s.locked.add(code)
        r = super().order(code, side, qty, price, market)
        if pre:
            s.locked.discard(code)
        if s.rng.random() < s.sc["p_slow"]:                      # 접수됐지만 응답이 끊기고, 주문 목록에는 조금 뒤에 나타남
            s.late[r["odno"]] = s.now() + dt.timedelta(seconds=s.rng.choice([0, 1, 3]))
            s.ck[0] += dt.timedelta(seconds=8)
            raise KISError("NET", "ReadTimeout(시험)")
        s.boom()
        return r


def one(seed, verbose=False):
    rng = random.Random(seed)
    t = lambda h, m, s=0: dt.datetime(D.year, D.month, D.day, h, m, s, tzinfo=A.KST)  # noqa: E731
    clock = [t(8, 30)]
    out = []
    kind = rng.choice(["none", "preopen", "open", "stop", "random"])
    if kind == "preopen":
        out = [(t(8, 30), t(9, 0) + dt.timedelta(seconds=rng.randint(0, 120)))]
    elif kind == "open":
        a = t(8, 59) + dt.timedelta(seconds=rng.randint(0, 60))
        out = [(a, a + dt.timedelta(seconds=rng.randint(20, 190)))]
    elif kind == "stop":
        out = [(t(10, 0), t(10, rng.randint(1, 40)))]
    elif kind == "random":
        for _ in range(6):
            a = t(8, 35) + dt.timedelta(seconds=rng.randint(0, 22000))
            out.append((a, a + dt.timedelta(seconds=rng.randint(5, 400))))
    rough = rng.random()
    sc = {"out": out, "p_get": 0.05 * rough, "p_lost": 0.15 * rough, "p_rate": 0.1 * rough, "p_slow": 0.3 * rough, "p_empty": 0.05 * rough,
          "crash": rng.choice([0, 0, 1, 3]), "p_crash": 0.2}
    home = tempfile.mkdtemp(prefix="tt-chaos-")
    os.environ.update(AUTOTRADE_HOME=home, KIS_ENV="paper", KIS_APP_KEY="x", KIS_APP_SECRET="y", KIS_CANO="12345678")
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "LIVE_START"):
        os.environ.pop(k, None)
    A.HOME = Path(home)
    A.now_kst = lambda: clock[0]
    A.today = lambda: clock[0].date()
    A.time.time = lambda: clock[0].timestamp()
    A.write_json = lambda p, o: None
    F = Broken(clock, rng, sc)
    F.px.update({"100001": 10000, "100002": 20000, "100003": 5000, "100004": 8000, "200001": 49800, "200002": 19900, "200003": 9500, "200004": 1000, "900009": 1000})
    F.sd.update({"100001": 10000, "100002": 20000, "100003": 5000, "100004": 8000, "900009": 1000, "200001": 49000, "200002": 19800, "200003": 9100, "200004": 1000})
    F.hold.update({"100001": 500, "100002": 300, "100003": 800, "100004": 600, "153130": 400, "133690": 200, "900009": 100})
    F.cash = 1_000_000.0
    msgs, box = [], {}

    def boot():
        tr = A.Trader()
        tr.kis = F
        tr.tell = msgs.append
        tr.S.log = (lambda m: print(f"{clock[0]:%H:%M:%S} {m}")) if verbose else (lambda m: None)
        tr.poll_commands = lambda: None
        tr.snapshot = tr.publish = lambda *a, **k: None
        tr.start_plan = lambda deadline: None
        box["tr"], box["mon"], box["in"] = tr, clock[0], False
        return tr

    tr = boot()
    tr.S.st["halt"] = False
    tr.S.st["init_done"] = True
    for c, q, st in (("100001", 500, 9000), ("100002", 300, 18000), ("100003", 800, 4500), ("100004", 600, 7000)):
        tr.S.st["owned"][c] = {"qty": q, "stop": st, "since": "2026-12-10", "name": c}
    pos = lambda c, ex, st, cl: {"sym": c + ".KS", "exit": ex, "stop": st, "close": cl, "ret": 0}  # noqa: E731
    od = lambda c, l, s, w, cl: {"sym": c + ".KS", "g": "A", "limit": l, "stop": s, "w": w, "close": cl}  # noqa: E731
    plan = {"asof": str(tr.prev_open(D)), "ddm": 1.0, "kr_idle": "BOND", "weights": W_, "etf": ETFS, "fund": {"key": True}, "names": {},
            "positions": [pos("100001", "50일선 이탈", 9000, 10000), pos("100003", None, 4600, 5000), pos("100004", None, 7000, 8000)],      # 100002는 장부에 없음 → 매도
            "orders": [od("200001", 50000, 46000, 12.0, 49000), od("200002", 20100, 18500, 10.0, 19800), od("200003", 9300, 8600, 10.0, 9100)],
            "backups": [od("200004", 1050, 950, 8.0, 1000)]}
    (tr.S.d / "plans" / f"{plan['asof']}.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    tr.S.save()

    def tick():                                                    # 시간이 흐를 때마다: 시세 변화·체결·손절 감시(따로 도는 스레드 흉내)
        n = clock[0]
        if n >= t(9, 0):
            F.px["100003"] = 5000 if n < t(10, 2) else (4550 if n < t(10, 6) else 4800)        # 10:02~10:06만 손절가(4,600) 아래
            F.px["200002"] = 19900 if n < t(13, 0) else 18400                                # 오늘 산 종목도 13시에 손절가 아래
            F.match()
        x = box["tr"]
        if not box["in"] and t(9, 0, 40) <= n < t(15, 29, 30) and (n - box["mon"]).total_seconds() >= 3:
            box["mon"], box["in"] = n, True
            try:
                x.monitor_once()
            except Exception:                                      # noqa: BLE001
                pass
            finally:
                box["in"] = False

    def sleep(sec):
        end = clock[0] + dt.timedelta(seconds=sec)
        while clock[0] < end:
            clock[0] += dt.timedelta(seconds=min(3.0, (end - clock[0]).total_seconds()))
            tick()
    A.time.sleep = sleep
    n_crash = 0
    while clock[0] < t(16, 0):
        try:
            box["tr"].step()
            fine = clock[0] < t(9, 12) or t(9, 59) < clock[0] < t(10, 8)
            sleep(1 if fine else 10)
        except Crash:
            n_crash += 1
            clock[0] += dt.timedelta(seconds=rng.choice([5, 20, 60]))
            while True:
                try:
                    boot()
                    break
                except Crash:
                    pass
        except Exception:                                          # noqa: BLE001
            sleep(10)
    tr = box["tr"]
    bad = []
    H = {c: q for c, q in F.hold.items() if q}
    down = lambda a, b: sum((min(y, b) - max(x, a)).total_seconds() for x, y in out if y > a and x < b)  # noqa: E731
    for c, why in (("100001", "규칙 매도"), ("100002", "장부에 없음")):
        if H.get(c):
            bad.append(f"{why} 안 팔림 {H[c]}")
    if down(t(10, 2), t(10, 6)) < 200 and H.get("100003"):
        bad.append(f"손절 안 팔림 {H['100003']}")
    if H.get("100004") != 600 or H.get("900009") != 100:
        bad.append(f"건드리면 안 되는 종목 변화 {H.get('100004')} {H.get('900009')}")
    if H.get("200003"):
        bad.append("시가>지정가인데 삼")
    buys = {}
    for o in F.orders:
        if o["side"] == "buy" and not o["orig"] and o["filled"]:
            buys[o["code"]] = buys.get(o["code"], 0) + o["filled"]
    tot = 1_000_000 + 500 * 10000 + 300 * 20000 + 800 * 5000 + 600 * 8000 + 400 * 110000 + 200 * 150000
    dup = []
    for c, lim, w in (("200001", 50000, 12.0), ("200002", 20100, 10.0), ("200004", 1050, 8.0)):
        want = tot * 0.7 * w / 100 / lim
        q = buys.get(c, 0)
        if q > want * 1.15:
            dup.append(c)
        ok_window = 285 - down(t(9, 0, 30), t(9, 4, 45)) > 100 and n_crash == 0
        if ok_window and q < want * 0.85:
            bad.append(f"매수 안 됨/모자람 {c} {q}/{want:.0f}")
        if c != "200002" and H.get(c, 0) and (tr.S.st["owned"].get(c, {}).get("qty") != H[c] or tr.S.st["owned"][c]["stop"] <= 0):
            bad.append(f"산 종목이 손절 감시에 없음 {c} 보유 {H[c]} 기록 {tr.S.st['owned'].get(c)}")
    if dup:
        bad.append(f"두 번 삼 {dup}")
    if H.get("200002"):
        bad.append(f"오늘 산 종목 손절 안 됨 {H['200002']}")
    shutil.rmtree(home, ignore_errors=True)
    return bad, {"kind": kind, "crash": n_crash, "rough": round(rough, 2), "lost": sum(1 for _ in F.late)}


def main():
    n, s0 = int(sys.argv[1]) if len(sys.argv) > 1 else 150, int(sys.argv[2]) if len(sys.argv) > 2 else 0
    if n == 1:
        print(one(s0, True))
        return 0
    fails, crash, lost = [], 0, 0
    for s in range(s0, s0 + n):
        bad, info = one(s)
        crash += info["crash"]
        lost += info["lost"]
        if bad:
            fails.append(s)
            print(f"  ✗ {s} {info}: {'; '.join(bad)}", flush=True)
    print(f"고장 시험 {n}일 · 응답 끊긴 주문 {lost}건 · 강제 종료 {crash}번 · 실패한 날 {len(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
