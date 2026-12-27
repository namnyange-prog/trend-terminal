# -*- coding: utf-8 -*-
"""자동매매 실행기 시험(가짜 증권사·가짜 시계). 리눅스·윈도우 모두에서 돌림.

  python tests/test_autotrade.py        → 실패가 있으면 종료 코드 1
종목은 가짜 번호(111111 등)만 씁니다.
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import threading
import time as _t
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_kis import A, make, plan_file           # noqa: E402

REAL_SLEEP = _t.sleep
REAL_TIME = _t.time
TMP = Path(tempfile.mkdtemp(prefix="tt-test-"))
FAIL = []
W_ = {"KR": 0.7, "NDX": 0.3}
ETFS = {"NDX": ["133690", "TIGER 미국나스닥100"], "BOND": ["153130", "KODEX 단기채권"], "GOLD": ["411060", "ACE KRX금현물"]}


def check(name, ok, info=""):
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({info})" if info and not ok else ""), flush=True)
    if not ok:
        FAIL.append(name)


def home(name):
    p = TMP / name
    shutil.rmtree(p, ignore_errors=True)
    return str(p)


def reset_time():
    A.time.sleep = REAL_SLEEP
    A.time.time = REAL_TIME


def day_one():
    print("\n[첫날] 매수·VI·손절·취소 재시도·리밸런싱·입금·재시작·마감")
    clock = [dt.datetime(2026, 12, 17, 8, 35, tzinfo=A.KST)]
    tr, msgs = make(home("h1"), clock)
    F = tr.kis
    d = clock[0].date()
    asof = tr.prev_open(d)
    plan = {"asof": str(asof), "next": str(d), "ddm": 1.0, "kr_idle": "BOND", "weights": W_, "etf": ETFS, "fund": {"key": True},
            "names": {"111111.KS": "가나", "222222.KQ": "다라", "333333.KS": "마바", "444444.KS": "사아"},
            "orders": [{"sym": "111111.KS", "g": "A", "limit": 50000, "stop": 46000, "w": 15.0, "close": 49000},
                       {"sym": "222222.KQ", "g": "B", "limit": 9300, "stop": 8600, "w": 10.0, "close": 9100},
                       {"sym": "444444.KS", "g": "A", "limit": 20100, "stop": 18500, "w": 12.0, "close": 19800}],
            "backups": [{"sym": "333333.KS", "g": "B", "limit": 1050, "stop": 950, "w": 8.0, "close": 1000}], "positions": []}
    F.px.update({"111111": 49800, "222222": 9500, "333333": 1000, "444444": 19900, "999999": 100000})
    F.sd.update({"111111": 49000, "222222": 9100, "333333": 1000, "444444": 19800})
    F.oprc.update({"111111": 49800, "222222": 9500, "333333": 1000})
    F.hold["999999"] = 100
    F.cash -= 10_000_000
    plan_file(tr, asof, plan)
    F.oprc.pop("444444", None)
    calls = {"n": 0}
    orig_price = F.price

    def price_vi(c):
        r = orig_price(c)
        if c == "444444":
            calls["n"] += 1
            r["oprc"] = 0 if calls["n"] < 3 else 19950
        return r
    F.price = price_vi
    clock[0] = dt.datetime(2026, 12, 17, 8, 35, tzinfo=A.KST)
    tr.run_job("preopen", tr._jobs["preopen"])
    clock[0] = dt.datetime(2026, 12, 17, 9, 0, 30, tzinfo=A.KST)
    tr.run_job("buys", tr._jobs["buys"])
    F.price = orig_price
    check("시가>지정가 종목 대신 예비 종목 매수, VI 종목은 기다렸다 매수", sorted(tr.S.st["pending"]) == ["111111", "333333", "444444"],
          str(list(tr.S.st["pending"])))
    clock[0] = dt.datetime(2026, 12, 17, 9, 3, tzinfo=A.KST)
    F.px["111111"] = 45900
    tr.monitor_once()
    check("09:06 전에도 손절", F.hold.get("111111") == 0, str(F.hold.get("111111")))
    F.locked.add("444444")
    for o in F.orders:
        if o["code"] == "444444" and o["side"] == "buy" and not o["orig"]:
            o["left"] = o["qty"]; o["filled"] = 0
            F.hold["444444"] = F.hold.get("444444", 0) - o["qty"]; F.cash += o["qty"] * 19900
            part = o["qty"] // 2; o["filled"] = part; o["left"] = o["qty"] - part; o["avg"] = 19900
            F.hold["444444"] += part; F.cash -= part * 19900
    F.cancel_fail.add("444444")
    clock[0] = dt.datetime(2026, 12, 17, 9, 6, tzinfo=A.KST)
    tr.run_job("cancel", tr._jobs["cancel"])
    check("취소 실패 → 작업 실패로 남아 다시 시도", tr.S.job("cancel")["status"] == "fail" and list(tr.S.st["pending"]) == ["444444"])
    F.cancel_fail.discard("444444")
    clock[0] = dt.datetime(2026, 12, 17, 9, 7, 30, tzinfo=A.KST)
    if tr.due("cancel"):
        tr.run_job("cancel", tr._jobs["cancel"])
    check("다시 시도해 취소 완료·일부 체결만 보유", tr.S.job("cancel")["status"] == "done" and not tr.S.st["pending"]
          and tr.S.st["owned"].get("444444", {}).get("qty") == 188, str({k: v["qty"] for k, v in tr.S.st["owned"].items()}))
    clock[0] = dt.datetime(2026, 12, 17, 9, 15, tzinfo=A.KST)
    tr.run_job("rebalance", tr._jobs["rebalance"])
    acct = tr.account(); B = tr.bases(acct, W_); H = acct["holdings"]
    ndx = H["133690"]["value"] / B["total"] * 100
    check("첫 리밸런싱: 나스닥 30%·사람이 산 종목 제외", 29 <= ndx <= 31 and acct["other"] == 10_000_000, f"{ndx:.1f} {acct['other']}")
    F.cash += 20_000_000
    clock[0] = dt.datetime(2026, 12, 17, 15, 5, tzinfo=A.KST)
    tr.run_job("sweep_pm", tr._jobs["sweep_pm"])
    acct = tr.account(); B = tr.bases(acct, W_); H = acct["holdings"]
    ndx = H["133690"]["value"] / B["total"] * 100
    check("입금 2천만 원 → 목표대로 나눠 삼", 29 <= ndx <= 31 and acct["cash"] < 0.02 * B["total"], f"{ndx:.1f} cash {acct['cash']}")
    n0 = F.n
    tr.S.st["jobs"] = {}
    clock[0] = dt.datetime(2026, 12, 17, 8, 40, tzinfo=A.KST)
    for j in ("preopen", "buys", "rebalance"):
        tr.run_job(j, tr._jobs[j])
    check("재시작해 오늘 작업을 다시 돌려도 새 주문 0", F.n == n0, str(F.n - n0))
    clock[0] = dt.datetime(2026, 12, 17, 15, 40, tzinfo=A.KST)
    tr.run_job("close", tr._jobs["close"])
    check("마감 보고", tr.S.job("close")["status"] == "done" and any("마감" in m for m in msgs))


def failures():
    print("\n[사고 상황] 분할·오래된 손절가·하한가·끊긴 주문·오래된 계획·동시 실행·모의/실전 분리")
    clock = [dt.datetime(2026, 12, 18, 8, 35, tzinfo=A.KST)]
    tr, msgs = make(home("h2"), clock)
    F = tr.kis
    d = clock[0].date()
    asof = tr.prev_open(d)
    base = {"asof": str(asof), "next": str(d), "ddm": 1.0, "kr_idle": "BOND", "weights": W_, "etf": ETFS, "fund": {"key": True},
            "names": {"111111.KS": "가나", "555555.KS": "자차"}, "orders": [], "backups": [], "positions": []}
    tr.S.st["owned"]["111111"] = {"qty": 200, "stop": 46000, "since": "2026-12-10", "name": "가나"}
    F.hold["111111"] = 200; F.px["111111"] = 10000; F.sd["111111"] = 9800; F.cash -= 2_000_000
    plan_file(tr, asof, dict(base, positions=[{"sym": "111111.KS", "exit": None, "stop": 46000, "close": 49000, "ret": 0}]))
    tr.run_job("preopen", tr._jobs["preopen"])
    check("액면분할(5:1): 손절가 46,000 → 9,200", abs(tr.S.st["owned"]["111111"]["stop"] - 9200) < 1, str(tr.S.st["owned"]["111111"]["stop"]))
    clock[0] = dt.datetime(2026, 12, 18, 9, 1, tzinfo=A.KST)
    tr.monitor_once()
    check("분할 날 잘못 손절 안 함", F.hold["111111"] == 200)
    tr.S.st["owned"]["111111"]["stop"] = 46000
    tr.monitor_once()
    check("손절가가 어제 종가보다 높으면 자동 손절 멈춤", F.hold["111111"] == 200)
    F.px["555555"] = 2000; F.sd["555555"] = 2000; F.oprc["555555"] = 2000
    plan_file(tr, asof, dict(base, orders=[{"sym": "555555.KS", "g": "A", "limit": 10300, "stop": 9300, "w": 10.0, "close": 10000}]))
    clock[0] = dt.datetime(2026, 12, 18, 9, 0, 30, tzinfo=A.KST)
    tr.S.st["jobs"] = {}
    tr.run_job("buys", tr._jobs["buys"])
    check("신호 뒤 분할된 종목은 매수 안 함", F.hold.get("555555", 0) == 0)
    tr.S.st["owned"]["111111"]["stop"] = 9500; F.px["111111"] = 9000; F.locked.add("111111")
    clock[0] = dt.datetime(2026, 12, 18, 10, 0, tzinfo=A.KST)
    for _ in range(3):
        tr.monitor_once()
    live = sum(1 for o in F.orders if o["code"] == "111111" and o["side"] == "sell" and not o["orig"])
    check("하한가: 손절 주문이 살아 있으면 다시 안 냄", live == 1, str(live))
    for o in F.orders:
        if o["code"] == "111111" and o["left"]:
            o["left"] = 0
    F.reject.add("111111")
    t0 = clock[0]
    for k in range(400):                                          # 20분 동안 계속 거부 → 포기하지 않고 간격을 늘려 계속 시도
        clock[0] = t0 + dt.timedelta(seconds=3 * (k + 1))
        tr.monitor_once()
    n_try = tr._sell_try["111111"][1]
    check("거부돼도 포기하지 않음(간격은 최대 2분)", 10 <= n_try <= 20 and any("실패했습니다" in m for m in msgs), str(n_try))
    F.reject.discard("111111"); F.locked.discard("111111"); F.px["111111"] = 9700      # 손절가 위로 되돌아와도 한 번 닿은 손절은 끝까지
    clock[0] += dt.timedelta(seconds=130)
    tr.monitor_once()
    check("거부가 풀리면 바로 팔림", F.hold["111111"] == 0, str(F.hold["111111"]))
    tr.S.journal({"key": "sweep|153130|buy|남은 현금", "stage": "intent", "code": "153130", "side": "buy", "qty": 10})
    F.orders.append({"odno": "X9", "orgno": "06010", "code": "153130", "side": "buy", "qty": 10, "filled": 10, "avg": 110000, "left": 0,
                     "cancelled": False, "orig": "", "price": 110000})
    n0 = F.n
    r = tr.send("sweep", "153130", "buy", 10, 110005, why="남은 현금")
    check("보내다 끊긴 주문은 증권사 목록에서 찾아 다시 안 냄", (r or {}).get("odno") == "X9" and F.n == n0)
    for f in (tr.S.d / "plans").glob("*.json"):
        f.unlink()
    plan_file(tr, "2026-12-10", base)
    check("오래된 계획은 쓰지 않음", tr.plan_for(d) is None)
    A.time.sleep = lambda s: REAL_SLEEP(min(s, 0.05))
    F.hold["111111"] = 200
    tr.S.st["owned"]["111111"] = {"qty": 200, "stop": 9500, "since": "2026-12-10", "name": "가나"}
    clock[0] += dt.timedelta(minutes=5)
    F.px["111111"] = 9900
    tr.S.st["init_done"] = False; tr.S.st["must_sell"] = {}; tr._sell_try = {}
    errs = []

    def mon():
        for i in range(40):
            try:
                tr.monitor_once()
            except Exception as e:                                # noqa: BLE001
                errs.append(repr(e))
            if i == 20:
                F.px["111111"] = 9000
            REAL_SLEEP(0.01)
    t = threading.Thread(target=mon)
    t.start()
    tr.run_job("rebalance", tr._jobs["rebalance"])
    t.join()
    ok_state = bool(json.loads((tr.S.d / "state.json").read_text(encoding="utf-8")))
    check("손절 감시와 리밸런싱이 동시에 돌아도 오류 없음·손절 체결", not errs and F.hold["111111"] == 0 and ok_state, str(errs[:2]))
    A.time.sleep = lambda s: None
    os.environ.update(KIS_ENV="real", ALLOW_REAL="yes", KIS_CANO="87654321")
    tr2 = A.Trader()
    check("모의·실전 기록 폴더가 따로", tr.S.d.name == "paper-5678" and tr2.S.d.name == "real-4321"
          and tr2.S.st["init_done"] is False and not tr2.S.st["owned"], f"{tr.S.d.name} {tr2.S.d.name}")
    os.environ.update(KIS_ENV="paper", KIS_CANO="12345678")
    os.environ.pop("ALLOW_REAL", None)


def days():
    print("\n[하루 시간표] 보통 날·새해 첫날·수능일(감지/설정)·달력에 없는 휴장")

    def run_day(name, day, actual_open, closed=False, override=None):
        clock = [dt.datetime.combine(day, dt.time(6, 50), A.KST)]
        if override:
            os.environ["SESSION_OVERRIDES"] = override
        else:
            os.environ.pop("SESSION_OVERRIDES", None)
        tr, msgs = make(home(name), clock)
        A.time.sleep = lambda sec: clock.__setitem__(0, clock[0] + dt.timedelta(seconds=sec))
        calls = []

        def stub(n):
            def f():
                calls.append((clock[0].strftime("%H:%M:%S"), n))
            return f
        real_buys = tr.job_buys

        def buys():
            calls.append((clock[0].strftime("%H:%M:%S"), "buys"))
            real_buys()
        tr.market_opened = lambda: (not closed) and clock[0] >= actual_open
        tr.plan_for = lambda d: None
        tr._jobs = {k: stub(k) for k in tr._jobs}
        tr._jobs["buys"] = buys
        tr.start_plan = lambda deadline: tr.S.st.__setitem__("plan_try", clock[0].timestamp())
        tr.plan_after_close = lambda d: None
        mon = []
        tr.monitor_once = lambda: mon.append(clock[0])
        while clock[0].hour < 22:
            tr.step()
            n = clock[0]; d = n.date()
            if tr.S.st["cal"].get(str(d), True) and "_day" in tr.S.st["jobs"].get(str(d), {}):
                o, c = tr.session(d)
                if o + dt.timedelta(seconds=40) <= n < c - dt.timedelta(seconds=30) and (not mon or (n - mon[-1]).total_seconds() >= 10):
                    tr.monitor_once()
            clock[0] += dt.timedelta(seconds=10)
        o, c = tr.session(day)
        os.environ.pop("SESSION_OVERRIDES", None)
        return calls, mon, (o.strftime("%H:%M"), c.strftime("%H:%M")), tr.S.st["cal"].get(str(day))

    normal = [("08:35:00", "preopen"), ("09:00:30", "buys"), ("09:06:00", "cancel"), ("09:10:00", "sweep"), ("09:15:00", "rebalance"),
              ("15:05:00", "sweep_pm"), ("15:40:00", "close")]
    calls, mon, ses, _ = run_day("d1", dt.date(2026, 12, 18), dt.datetime(2026, 12, 18, 9, 0, tzinfo=A.KST))
    check("보통 날 작업 시각", calls == normal, str(calls))
    check("보통 날 손절 감시 09:00:40~15:29:20", bool(mon) and mon[0].strftime("%H:%M:%S") == "09:00:40" and mon[-1].strftime("%H:%M:%S") == "15:29:20")
    calls, mon, ses, _ = run_day("d2", dt.date(2027, 1, 4), dt.datetime(2027, 1, 4, 10, 0, tzinfo=A.KST))
    check("새해 첫 거래일 10:00~15:30", ses == ("10:00", "15:30") and calls[0] == ("09:35:00", "preopen") and calls[-1] == ("15:40:00", "close"),
          f"{ses} {calls}")
    calls, mon, ses, _ = run_day("d3", dt.date(2027, 11, 18), dt.datetime(2027, 11, 18, 10, 0, tzinfo=A.KST))
    check("수능일(모름): 감지해 1시간 미룸 10:00~16:30", ses == ("10:00", "16:30") and ("10:00:30", "buys") in calls and calls[-1] == ("16:40:00", "close"),
          f"{ses} {calls}")
    calls, mon, ses, _ = run_day("d4", dt.date(2027, 11, 18), dt.datetime(2027, 11, 18, 10, 0, tzinfo=A.KST), override="2027-11-18=10:00-16:30")
    check("수능일(설정): 처음부터 10시 기준", calls[0] == ("09:35:00", "preopen") and ses == ("10:00", "16:30"), f"{ses} {calls}")
    calls, mon, ses, cal = run_day("d5", dt.date(2027, 3, 3), None, closed=True)
    check("달력에 없는 휴장 → 주문·감시 없음", cal is False and not mon and not any(n == "cancel" for _, n in calls), f"{cal} {calls}")


def files():
    print("\n[파일] 설정 BOM·원자적 교체(읽는 중에도)·중복 실행 잠금")
    h = Path(home("f1"))
    h.mkdir(parents=True)
    A.HOME = h
    (h / ".env").write_bytes("\ufeffTT_TEST_KEY=abc # 설명\r\nTT_TEST_2='x y'\r\n".encode("utf-8"))
    os.environ.pop("TT_TEST_KEY", None); os.environ.pop("TT_TEST_2", None)
    A.load_env()
    check("메모장 BOM·CRLF·줄 끝 설명 처리", os.environ.get("TT_TEST_KEY") == "abc" and os.environ.get("TT_TEST_2") == "x y",
          f"{os.environ.get('TT_TEST_KEY')!r} {os.environ.get('TT_TEST_2')!r}")
    f = h / "s.json"
    A.write_json(f, {"n": 0})
    stop = threading.Event(); bad = []

    def reader():
        while not stop.is_set():
            try:
                json.loads(A.read_text(f))                     # 실제 코드가 쓰는 읽기
            except (OSError, ValueError) as e:
                bad.append(repr(e))
    t = threading.Thread(target=reader); t.start()
    errs = []
    for i in range(1500):
        try:
            A.write_json(f, {"n": i, "pad": "x" * 2000})
        except OSError as e:
            errs.append(repr(e))
    stop.set(); t.join()
    check("읽는 중에 1500번 바꿔 써도 실패 0·깨진 읽기 0", not errs and not bad, f"{errs[:1]} {bad[:1]}")
    l1 = A.single_instance()
    import subprocess
    code = ("import sys; sys.path.insert(0, r'%s'); import autotrade as A; from pathlib import Path; A.HOME = Path(r'%s'); "
            "print('LOCK' if A.single_instance() else 'BUSY')") % (str(Path(A.__file__).parent), str(h))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    check("실행기가 이미 돌면 두 번째는 못 뜸", l1 is not None and r.stdout.strip() == "BUSY", r.stdout + r.stderr[-300:])
    l1.close()
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    check("먼저 것이 끝나면 다음 것이 뜸", r.stdout.strip() == "LOCK", r.stdout + r.stderr[-300:])


def lost_reply():
    print("\n[응답 끊김] 접수는 됐는데 주문 목록에 늦게 뜨는 매수 → 두 번 사지 않음")
    from kis import KISError
    for lag in (4, 10, 12, 25, 40):                                         # 주문 목록 조회 몇 번 동안 새 주문이 안 보이는지(3초 간격: 12≈36초, 25≈75초, 40 = 끝내 안 보임)
        clock = [dt.datetime(2026, 12, 17, 9, 1, tzinfo=A.KST)]
        tr, msgs = make(home(f"lag{lag}"), clock)
        F = tr.kis
        F.px["111111"] = 50000
        st = {"hide": 0, "first": True}
        o_order, o_fills = F.order, F.fills

        def order(*a, _st=st, _o=o_order, _lag=lag, **k):
            r = _o(*a, **k)
            if _st["first"]:
                _st["first"], _st["hide"] = False, _lag
                raise KISError("NET", "ReadTimeout", "buy")
            return r

        def fills(day=None, _st=st, _f=o_fills):
            out = _f(day)
            if _st["hide"] > 0:
                _st["hide"] -= 1
                return out[:-1]
            return out
        F.order, F.fills = order, fills
        res, qty, msg = tr.buy_sure("111111", 50000, 46000, 5_000_000, 20_000_000, "돌파 A", "가나", clock[0] + dt.timedelta(minutes=3))
        buys = [o for o in F.orders if o["side"] == "buy"]
        check(f"목록이 {lag}번 늦게 떠도 매수는 한 번", len(buys) == 1 and F.hold.get("111111") == 100,
              f"주문 {[(o['odno'], o['qty']) for o in buys]}")
        rec = [r for r in tr.S.today_journal() if r.get("recovered")]
        check(f"목록이 {lag}번 늦게 떠 찾은 매수도 '오늘 산 종목'으로 셈",
              any(r.get("job") == "buys" and r.get("side") == "buy" and r.get("code") == "111111" for r in rec), str(rec))
        st["hide"] = 0
        tr.adopt_orphans()
        check(f"목록이 {lag}번 늦게 떠도 손절 감시에 들어감", "111111" in tr.S.st["pending"] or "111111" in tr.S.st["owned"]
              or (res and res.get("odno") == "O1"), str(tr.S.st["pending"]))
        if lag == 40:                                               # 잔고로 넣어 둔 뒤 주문이 목록에 보이면: 겹친 주문으로 보고 취소하지 않고, 수량을 두 번 세지 않음
            tr.adopt_orphans()
            o = tr.S.st["owned"].get("111111", {})
            check("잔고로 찾은 매수가 나중에 목록에 보여도 수량을 두 번 세지 않음", o.get("qty") == 100 and not o.get("from_bal"), str(o))
            check("잔고로 찾은 매수에 '겹친 주문 정리' 알림 없음", not any("겹친" in m for m in msgs), str(msgs[-2:]))
        reset_time()
    # 증권사에 닿지도 않은 주문(응답 끊김처럼 보임) → 목록·잔고 확인 뒤 한 번만 다시 냄
    clock = [dt.datetime(2026, 12, 17, 9, 1, tzinfo=A.KST)]
    tr, msgs = make(home("lost"), clock)
    F = tr.kis
    F.px["111111"] = 50000
    st = {"first": True}
    o_order = F.order

    def order2(*a, _st=st, _o=o_order, **k):
        if _st["first"]:
            _st["first"] = False
            raise KISError("NET", "ReadTimeout", "buy")
        return _o(*a, **k)
    F.order = order2
    res, qty, msg = tr.buy_sure("111111", 50000, 46000, 5_000_000, 20_000_000, "돌파 A", "가나", clock[0] + dt.timedelta(minutes=3))
    buys = [o for o in F.orders if o["side"] == "buy"]
    check("정말 안 들어간 매수는 확인 뒤 한 번만 다시 냄", len(buys) == 1 and res is not None and F.hold.get("111111") == 100,
          f"{[(o['odno'], o['qty']) for o in buys]} {msg}")
    reset_time()


def gateway():
    """진짜 증권사 연결 코드(kis.py)에 가짜 응답을 넣어 확인: 호출 한도·느린 응답·중계 서버 장애·토큰 만료."""
    print("\n[증권사 응답] 호출 한도·느린 응답·서버 장애 때 매수를 두 번 보내지 않음")
    import requests
    import kis as K

    class R:
        def __init__(self, status, d):
            self.status_code, self.d, self.headers = status, d, {}

        def json(self):
            if self.d is None:
                raise ValueError("HTML")
            return self.d
    OK = R(200, {"rt_cd": "0", "output": {"ODNO": "77", "KRX_FWDG_ORD_ORGNO": "1"}})

    def limit(c):
        return R(500, {"rt_cd": "1", "msg_cd": c, "msg1": "초당 거래건수 초과(시험)"})
    route = R(500, {"rt_cd": "1", "msg_cd": "EGW00202", "msg1": "GW라우팅 중 오류(시험)"})

    def client(replies):
        k = K.KIS("paper", "key", "sec", "12345678")
        k._tok, k._exp, k.gap = "t", _t.time() + 86400, 0
        sent = []

        class S:
            def post(self, url, headers=None, data=None, json=None, timeout=None):
                if url.endswith("/oauth2/tokenP"):
                    return R(200, {"access_token": "t2", "expires_in": 86400})
                sent.append(headers["authorization"])
                x = replies.pop(0)
                if isinstance(x, Exception):
                    raise x
                return x

            def get(self, url, headers=None, params=None, timeout=None):
                return self.post(url, headers=headers)
        k._tls.s = S()
        return k, sent

    def run(replies, side="buy"):
        k, sent = client(replies)
        try:
            return k.order("111111", side, 1, 1000)["odno"], len(sent), sent
        except K.KISError as e:
            return e.code, len(sent), sent
    slept, _s = [], K.time.sleep
    K.time.sleep = slept.append
    try:
        for c in ("EGW00201", "EGW00215"):
            got, n, _ = run([limit(c), limit(c), OK])
            check(f"호출 한도({c})는 접수 전 거절 → 쉬었다 다시 내서 한 번 접수", got == "77" and n == 3, f"{got} {n}")
            got, n, _ = run([limit(c)] * 4)
            check(f"호출 한도({c})가 계속되면 '다시 시도' 오류", got == "RETRY" and n == 4, f"{got} {n}")
        check("한도 초과 뒤엔 쉬었다 다시", any(x >= 1.5 for x in slept), str(slept[:4]))
        got, n, _ = run([requests.exceptions.ReadTimeout("시험"), OK])
        check("응답이 끊긴 매수는 그 자리에서 다시 보내지 않음", got == "NET" and n == 1, f"{got} {n}")
        got, n, _ = run([requests.exceptions.ConnectTimeout("시험"), OK])
        check("닿기 전에 끊긴 매수는 다시 보냄", got == "77" and n == 2, f"{got} {n}")
        got, n, _ = run([R(502, None), OK])
        check("서버 오류 화면(502)이 온 매수도 '접수 모름'", got == "NET" and n == 1, f"{got} {n}")
        got, n, _ = run([route, OK])
        check("중계 서버 장애(EGW00202)가 온 매수도 '접수 모름' → 주문 목록부터 확인", got == "NET" and n == 1, f"{got} {n}")
        got, n, _ = run([route, OK], "sell")
        check("매도는 바로 다시 낼 수 있는 오류로(손절이 늦어지지 않게)", got == "EGW00202" and n == 1, f"{got} {n}")
        got, n, _ = run([R(200, {"rt_cd": "1", "msg_cd": "APBK0919", "msg1": "거절(시험)"}), OK])
        check("증권사가 내용을 보고 거절한 매수는 거절 그대로", got == "APBK0919" and n == 1, f"{got} {n}")
        got, n, sent = run([R(500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "만료(시험)"}), OK])
        check("토큰이 만료되면 새로 받아 한 번 접수", got == "77" and sent == ["Bearer t", "Bearer t2"], f"{got} {sent}")
    finally:
        K.time.sleep = _s
    # 실행기까지 이어서: 중계 서버 장애 응답이 왔지만 실제로는 접수된 매수 → 한 번만
    clock = [dt.datetime(2026, 12, 17, 9, 1, tzinfo=A.KST)]
    tr, _ = make(home("gw"), clock)
    F = tr.kis
    F.px["111111"] = 50000
    st = {"first": True}
    o_order = F.order

    def order(*a, **k):
        r = o_order(*a, **k)
        if st["first"]:
            st["first"] = False
            kk, _n = client([route])
            kk.order(*a[:4])                                     # 진짜 연결 코드가 이 응답을 어떤 오류로 바꾸는지 그대로 씀
        return r
    F.order = order
    tr.buy_sure("111111", 50000, 46000, 5_000_000, 20_000_000, "돌파 A", "가나", clock[0] + dt.timedelta(minutes=3))
    n = len([o for o in F.orders if o["side"] == "buy"])
    check("장애 응답이 왔지만 접수된 매수 → 두 번 사지 않음", n == 1 and F.hold.get("111111") == 100, f"매수 {n}건 {F.hold.get('111111')}주")


def dup_cancel():
    print("\n[겹친 매수] 겹친 주문의 취소가 거절·끊겨도 작업이 멈추지 않고, 다음 확인 때 다시 취소")
    from kis import KISError
    clock = [dt.datetime(2026, 12, 17, 9, 1, tzinfo=A.KST)]
    tr, msgs = make(home("dupcx"), clock)
    F = tr.kis
    F.px["111111"] = 50000
    res, qty, _m = tr.buy_sure("111111", 50000, 46000, 5_000_000, 20_000_000, "돌파 A", "가나", clock[0] + dt.timedelta(minutes=3))
    F.order("111111", "buy", qty, 49000)                                   # 같은 종목·같은 수량의 겹친 매수(체결 안 됨)
    dup = F.orders[-1]["odno"]
    o_cancel, calls = F.cancel, []

    def cancel(odno, orgno):                                               # 느린 응답 뒤 다시 보낸 취소처럼: 거절
        calls.append(odno)
        raise KISError("APBK0344", "정정취소 가능 수량이 없습니다(시험)", "cancel")
    F.cancel = cancel
    err = None
    try:
        tr.adopt_orphans()
    except Exception as e:                                                 # noqa: BLE001
        err = e
    d = str(clock[0].date())
    check("겹친 매수 취소가 거절돼도 오류로 멈추지 않음", err is None and calls == [dup], f"{err!r} {calls}")
    check("취소 확인 안 된 겹친 주문은 '정리됨'으로 적지 않음", dup not in tr.S.st["booked"].get(d, []) and not any("겹친" in m for m in msgs),
          f"{tr.S.st['booked']} {msgs[-1:]}")
    F.cancel = o_cancel
    tr.adopt_orphans()
    live = [o for o in F.orders if o["odno"] == dup][0]
    check("다음 확인 때 다시 취소해 정리", live["left"] == 0 and dup in tr.S.st["booked"].get(d, []) and any("겹친" in m for m in msgs),
          f"{live} {msgs[-1:]}")
    check("겹친 주문 정리 뒤에도 매수는 처음 것 한 번분만", F.hold.get("111111") == qty, str(F.hold.get("111111")))
    reset_time()


if __name__ == "__main__":
    print(f"시험 폴더: {TMP} · {sys.platform} · 파이썬 {sys.version.split()[0]}")
    for fn in (files, day_one, failures, days, lost_reply, gateway, dup_cancel):
        try:
            fn()
        except Exception as e:                                       # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} 실행 중 예외", False, repr(e))
        finally:
            reset_time()
    print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if FAIL else 0)
