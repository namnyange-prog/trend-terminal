# -*- coding: utf-8 -*-
"""텔레그램 대시보드 시험(가짜 증권사·가짜 텔레그램 — 실제 네트워크 없음).

  python tests/test_tg_dash.py        → 실패가 있으면 종료 코드 1
확인: 화면 7개가 다 그려짐(4,096자 안), 단추로 화면 바꾸기(메시지 편집), 멈춤·재개는 확인 단추로만, 다른 채팅·오래된 확인 단추는 무시,
     관리자 지정 시 다른 사람은 멈춤 못 함, 키·토큰·계좌번호가 화면에 안 나옴, 손절 감시·주문 경로와 따로 돎.
"""
import datetime as dt
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_kis import A, make, plan_file           # noqa: E402
import tg_dash as TD                               # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tt-dash-"))
FAIL = []
TOKEN, CHAT, OTHER = "123456:SECRET-TOKEN-xyz", "777000111", "555"


def check(name, ok, info=""):
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({info})" if info and not ok else ""), flush=True)
    if not ok:
        FAIL.append(name)


class FakeTG:
    """api.telegram.org 대신: 보낸 것을 모으고, getUpdates로 줄 것을 쌓아 둠."""

    def __init__(self):
        self.sent, self.updates, self.n, self.mid = [], [], 0, 100

    class R:
        def __init__(self, d):
            self.d, self.status_code = d, 200

        def json(self):
            return self.d

    def post(self, url, json=None, data=None, timeout=None):  # noqa: A002
        m = url.rsplit("/", 1)[-1]
        body = json if json is not None else data
        self.sent.append((m, body))
        if m == "sendMessage":
            self.mid += 1
            return self.R({"ok": True, "result": {"message_id": self.mid}})
        return self.R({"ok": True, "result": True})

    def get(self, url, params=None, timeout=None):
        ups, self.updates = self.updates, []
        return self.R({"ok": True, "result": ups})

    def text(self, chat, t):
        self.n += 1
        self.updates.append({"update_id": self.n, "message": {"chat": {"id": int(chat)}, "text": t}})

    def press(self, chat, mid, data, who=None):
        self.n += 1
        self.updates.append({"update_id": self.n, "callback_query": {"id": f"cb{self.n}", "data": data, "from": {"id": int(who or chat)},
                                                                     "message": {"message_id": mid, "chat": {"id": int(chat)}}}})

    def last(self, method):
        return next((b for m, b in reversed(self.sent) if m == method), None)


def setup():
    clock = [dt.datetime(2026, 12, 22, 10, 15, tzinfo=A.KST)]
    tr, msgs = make(str(TMP / "h"), clock)
    import os
    os.environ.update(TELEGRAM_BOT_TOKEN=TOKEN, TELEGRAM_CHAT_ID=CHAT)
    os.environ.pop("TELEGRAM_ADMIN_IDS", None)
    tg = FakeTG()
    A.requests.post, A.requests.get = tg.post, tg.get
    tr.poll_commands = A.Trader.poll_commands.__get__(tr)        # make()가 꺼 둔 것을 다시 켬
    F = tr.kis
    F.px.update({"111111": 52000, "222222": 9800})
    F.hold.update({"111111": 100, "222222": 300, "153130": 200, "133690": 50})
    F.cash = 3_000_000
    with tr.S.lock:
        tr.S.st["owned"] = {"111111": {"qty": 100, "stop": 47000, "since": "2026-12-21", "name": "가나전자"},
                            "222222": {"qty": 300, "stop": 9300, "since": "2026-12-18", "name": "다라바이오"}}
        tr.S.st["eq_hist"] = {f"2026-12-{d:02d}": 50_000_000 * (1 + 0.003 * i) for i, d in enumerate((1, 2, 3, 4, 7, 8, 9, 10, 11, 14, 15, 16, 17, 18, 21))}
        tr.S.st["must_sell"] = {"222222": {"why": "손절", "day": "2026-12-22"}}
        tr.S.st["live_start"] = "2026-12-01"
    tr.S.journal({"key": "buys|111111|buy|돌파 A", "job": "buys", "code": "111111", "side": "buy", "qty": 100, "price": 50000, "ok": True, "odno": "O1", "why": "돌파 A"})
    tr.S.journal({"key": "monitor|222222|sell|손절#101500", "job": "monitor", "code": "222222", "side": "sell", "qty": 300, "market": True, "ok": False,
                  "err": "APBK0919 하한가", "why": "손절#101500"})
    plan_file(tr, "2026-12-21", {"asof": "2026-12-21", "orders": [{"sym": "333333.KS", "limit": 15100, "stop": 14000, "w": 14.0, "g": "A", "close": 15000}],
                                 "positions": [{"sym": "111111.KS", "exit": "", "stop": 47000, "close": 52000}], "backups": [], "kr_idle": "BOND", "ddm": 1.0,
                                 "names": {"333333.KS": "마바산업"}, "weights": {"KR": 0.7, "NDX": 0.15, "MSTR": 0.15},
                                 "mstr": {"f": 0.85, "asof": "2026-12-19", "band": 0.1}})
    (tr.S.d / "flows.json").write_text(json.dumps([{"d": "2026-12-10", "amount": 1_000_000}]), encoding="utf-8")
    tr.S.log("⚠ 시험 경고: 매도(손절)가 5번 실패했습니다")
    tr.account()
    return tr, tg, clock


def main():
    print(f"시험 폴더: {TMP}")
    tr, tg, clock = setup()
    S = tr.dash_state()
    print("\n[화면 7개]")
    for v in TD.VIEWS:
        txt, kb = TD.render(v, S)
        check(f"{TD.TITLE[v]} 화면이 그려짐(4,096자 안)", 50 < len(txt) < 4096 and kb["inline_keyboard"], f"{len(txt)}")
        check(f"{TD.TITLE[v]} 화면에 토큰·계좌번호 없음", TOKEN not in txt and "12345678" not in txt and "SECRET" not in txt)
    home, _ = TD.render("home", S)
    check("요약: 관리 자산·보유 수·주문 수·꼭 팔 목록", "관리 자산" in home and "한국 주식 2종목" in home and "오늘 주문 1건" in home and "꼭 팔 목록 1개" in home, home)
    hold, _ = TD.render("hold", S)
    check("보유: 종목별 수익률·손절가·여유·매도 중 표시", "가나전자 100주 +" in hold and "손절 47,000" in hold and "🛑 매도 중(손절)" in hold, hold)
    pnl, _ = TD.render("pnl", S)
    check("손익: 오늘·이번 달·누적(입출금 뺌)·최대 낙폭·추세 막대", all(k in pnl for k in ("오늘(전 거래일 대비)", "이번 달", "누적", "최대 낙폭", "▁")), pnl)
    orders, _ = TD.render("orders", S)
    check("주문: 성공·실패와 까닭", "✅" in orders and "❌" in orders and "하한가" in orders, orders)
    plan, _ = TD.render("plan", S)
    check("신호·계획: 매수 신호·손절·비중·MSTR 판단", "마바산업" in plan and "지정가 15,100" in plan and "MSTR: 몫 안 목표 85%" in plan, plan)
    errs, _ = TD.render("errors", S)
    check("오류: 오늘 경고가 보임", "시험 경고" in errs, errs)
    cfg, _ = TD.render("config", S)
    check("설정: 모드·한도·작업 시각", "모의투자" in cfg and "하루 주문 60건" in cfg and "매수 09:00" in cfg, cfg)
    check("빈 상태(처음 설치)도 오류 없이 그려짐", all(len(TD.render(v, {"env": "paper", "now": "2026-12-22T10:00:00"})[0]) > 20 for v in TD.VIEWS))
    check("원화 표기", TD.won(123_456_789) == "1억 2,345만" and TD.won(52_000_000) == "5,200만" and TD.won(-3000) == "-3,000원")

    print("\n[단추·명령]")
    tg.text(CHAT, "/대시보드")
    tr.poll_commands()
    b = tg.last("sendMessage")
    check("/대시보드 → 단추 달린 대시보드 메시지", b and "inline_keyboard" in json.dumps(b.get("reply_markup")) and "📟" in b["text"], str(b)[:200])
    mid = tg.mid
    check("대시보드 메시지 번호를 기억", tr.S.st.get("tg_dash", {}).get("id") == mid)
    for v in ("hold", "pnl", "orders", "plan", "errors", "config", "home"):
        tg.press(CHAT, mid, f"v:{v}")
        tr.poll_commands()
        e = tg.last("editMessageText")
        check(f"[{TD.TITLE[v]}] 단추 → 같은 메시지를 그 화면으로 바꿈", e and e["message_id"] == mid and TD.TITLE[v].split()[1] in e["text"], str(e)[:160])
    n_ans = sum(1 for m, _ in tg.sent if m == "answerCallbackQuery")
    check("단추마다 눌림 응답(시계 아이콘이 멈춤)", n_ans >= 7, n_ans)
    n0 = len(tr.kis.orders)
    tg.press(CHAT, mid, "r:hold")
    tr.poll_commands()
    check("새로고침: 잔고를 다시 읽고 화면 갱신(주문은 안 냄)", "잔고를 새로 읽었습니다" in json.dumps(tg.last("answerCallbackQuery"), ensure_ascii=False)
          and len(tr.kis.orders) == n0)

    print("\n[멈춤·재개는 확인 단추로만]")
    tg.press(CHAT, mid, "ask:halt")
    tr.poll_commands()
    e = tg.last("editMessageText")
    kb = e["reply_markup"]["inline_keyboard"][0]
    check("멈춤 단추 → 확인 화면(아직 안 멈춤)", "멈춤 확정" in kb[0]["text"] and not tr.S.st["halt"], str(kb))
    good = kb[0]["callback_data"]
    tg.press(CHAT, mid, "do:halt:deadbeef")
    tr.poll_commands()
    check("틀린 확인 번호 → 실행 안 함", not tr.S.st["halt"])
    tg.press(CHAT, mid, "ask:halt")
    tr.poll_commands()
    good = tg.last("editMessageText")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    tg.press(OTHER, mid, good)
    tr.poll_commands()
    check("다른 채팅에서 누른 단추 → 거절", not tr.S.st["halt"] and "허용되지 않은" in json.dumps(tg.last("answerCallbackQuery"), ensure_ascii=False))
    tg.press(CHAT, mid, good)
    tr.poll_commands()
    check("다른 채팅의 시도가 진짜 확인 단추를 무효로 만들지 않음 → 확정하면 멈춤", tr.S.st["halt"] and tr.S.st["halt_reason"] == "텔레그램 대시보드")
    tg.press(CHAT, mid, good)
    tr.S.st["halt"] = False
    tr.poll_commands()
    check("같은 확인 단추 두 번째 → 실행 안 함(1회용)", not tr.S.st["halt"])
    tr.S.st["halt"] = True
    tg.press(CHAT, mid, "ask:resume")
    tr.poll_commands()
    good = tg.last("editMessageText")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    clock[0] += dt.timedelta(seconds=TD.CONFIRM_SEC + 5)
    tg.press(CHAT, mid, good)
    tr.poll_commands()
    check("확인 시간(90초)이 지나면 재개 안 함", tr.S.st["halt"])
    tg.press(CHAT, mid, "ask:resume")
    tr.poll_commands()
    good = tg.last("editMessageText")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    tg.press(CHAT, mid, good)
    tr.poll_commands()
    check("재개 확정 → 다시 작동", not tr.S.st["halt"])
    tg.press(CHAT, mid + 5, "ask:halt")
    tr.poll_commands()
    good = tg.last("editMessageText")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    tg.press(CHAT, mid, good)
    tr.poll_commands()
    check("다른 대시보드 메시지의 확인 단추 → 실행 안 함", not tr.S.st["halt"])
    import os
    os.environ["TELEGRAM_ADMIN_IDS"] = "999"
    tg.press(CHAT, mid, "ask:halt")
    tr.poll_commands()
    check("관리자를 정해 두면 다른 사람은 멈춤 단추 못 씀", "관리자만" in json.dumps(tg.last("answerCallbackQuery"), ensure_ascii=False))
    os.environ.pop("TELEGRAM_ADMIN_IDS")
    tg.text(CHAT, "/멈춤")
    tr.poll_commands()
    check("글 명령 /멈춤은 그대로 됨", tr.S.st["halt"])
    tg.text(CHAT, "/재개@my_bot")
    tr.poll_commands()
    check("그룹식 /재개@봇이름 도 받음", not tr.S.st["halt"])
    tg.text(OTHER, "/멈춤")
    tr.poll_commands()
    check("다른 채팅의 /멈춤은 무시", not tr.S.st["halt"])

    print("\n[매매와 따로]")
    bad = {"n": 0}

    def boom(*a, **k):
        bad["n"] += 1
        raise RuntimeError("텔레그램 화면 오류(시험)")
    real = TD.render
    TD.render = boom
    tg.press(CHAT, mid, "v:hold")
    tr.poll_commands()
    TD.render = real
    check("화면 오류가 나도 실행기는 계속(예외가 밖으로 안 나옴)", bad["n"] == 1)
    tr.S.st["owned"]["111111"]["stop"] = 51000
    tr.kis.sd["111111"], tr.kis.px["111111"] = 52000, 50500                 # 어제 종가 52,000 → 지금 50,500 ≤ 손절가 51,000
    tr.monitor_once()
    check("대시보드를 쓰는 중에도 손절 감시는 그대로(손절가 아래로 → 매도)", any(o["side"] == "sell" and o["code"] == "111111" for o in tr.kis.orders))

    print("\n[텔레그램이 받기를 거절]")
    naps, _sl, _get = [], A.time.sleep, A.requests.get
    A.time.sleep = naps.append
    logs0 = tr.S.log
    logs = []
    tr.S.log = logs.append
    for d_, lo, hi, why in (({"ok": False, "error_code": 401, "description": "Unauthorized"}, 10, 10, "토큰 오류(401)"),
                            ({"ok": False, "error_code": 409, "description": "Conflict"}, 10, 10, "다른 곳에서 같은 봇을 읽는 중(409)"),
                            ({"ok": False, "error_code": 429, "parameters": {"retry_after": 35}}, 35, 35, "너무 잦음(429)"),
                            ({"ok": False, "error_code": 429, "parameters": {"retry_after": 99999}}, 300, 300, "아주 긴 대기도 5분까지"),
                            (["?"], 10, 10, "이상한 답")):
        naps.clear()
        A.requests.get = lambda *a, _d=d_, **k: tg.R(_d)
        tr.poll_commands(wait=20)
        check(f"{why} → 쉬었다 다시(쉬지 않고 끝없이 부르지 않음)", len(naps) == 1 and lo <= naps[0] <= hi, str(naps))
    check("거절 기록은 1시간에 한 번만", len([x for x in logs if "받기 거절" in x]) == 1 and TOKEN not in str(logs), str(logs))
    A.time.sleep, A.requests.get, tr.S.log = _sl, _get, logs0
    tg.text(CHAT, "/멈춤")
    tr.poll_commands(wait=20)
    check("다시 받아지면 명령이 그대로 됨", tr.S.st["halt"])

    print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
