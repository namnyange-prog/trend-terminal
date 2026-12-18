# -*- coding: utf-8 -*-
"""윈도우 설치 시험(GitHub 윈도우 PC에서 install.ps1 실행 뒤): 터미널 로그인·키 저장·실행기 재시작·강제 종료 복구·계획 계산.

공개 기록에 남으므로 종목 이름·번호·비중·키는 찍지 않습니다(개수·상태만).
  python tests/win_check.py C:\\TrendTerminal
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

BASE = Path(sys.argv[1] if len(sys.argv) > 1 else r"C:\TrendTerminal")
AH = BASE / "autotrade"
os.environ["AUTOTRADE_HOME"] = str(AH)
sys.path.insert(0, str(BASE / "app" / "tools"))
import dashboard                                                # noqa: E402

URL = "http://127.0.0.1:8787"
FAIL = []


def check(name, ok, info=""):
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({info})" if info else ""), flush=True)
    if not ok:
        FAIL.append(name)


def status():
    try:
        return json.loads((AH / "data" / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


jar = CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(path, body=None, tmo=60):
    h = {"X-TT": "1", "Origin": URL, "Content-Type": "application/json"}
    req = urllib.request.Request(URL + path, data=None if body is None else json.dumps(body).encode(), headers=h,
                                 method="GET" if body is None else "POST")
    try:
        with op.open(req, timeout=tmo) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}


def read(p):
    try:
        return Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def wait(fn, sec, step=2):
    t = time.time()
    while time.time() - t < sec:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


st = status()
check("실행기가 LOCAL SERVICE 계정으로 상태 파일을 씀", st.get("state") == "설정 필요", st.get("state", ""))
c, me = call("/api/me")
check("로그인 전에는 막힘", c == 200 and me.get("ok") is False and me.get("has_password") is True, str(me))
dashboard.set_password("ci-only-" + str(os.getpid()))
c, r = call("/api/login", {"password": "ci-only-" + str(os.getpid())})
check("로그인", c == 200 and r.get("ok"), str(c))
c, ov = call("/api/overview")
check("한눈에 자료(윈도우 표시)", c == 200 and ov.get("win") is True, str(c))
pid0 = st.get("pid")
vals = {"KIS_PAPER_APP_KEY": "CIFAKEKEY", "KIS_PAPER_APP_SECRET": "CIFAKESECRET", "KIS_PAPER_CANO": "00000000"}
if os.environ.get("DART_API_KEY"):
    vals["DART_API_KEY"] = os.environ["DART_API_KEY"]
c, r = call("/api/settings", {"values": vals})
check("터미널에서 키 저장(.env 쓰기)", c == 200 and r.get("ok"), r.get("msg", ""))
s2 = wait(lambda: (lambda s: s if s.get("pid") != pid0 and s.get("state") not in ("설정 필요", None) else None)(status()), 90)
check("설정이 바뀌면 실행기가 다시 시작해 새 키로 증권사 연결 시도", bool(s2), (s2 or status()).get("state", ""))
c, me = call("/api/settings")
txt = json.dumps(me, ensure_ascii=False)
check("저장한 키 값은 화면으로 다시 안 나옴", "CIFAKESECRET" not in txt and "CIFAKEKEY" not in txt)

pid1 = status().get("pid")
subprocess.run(["taskkill", "/PID", str(pid1), "/F"], capture_output=True)
s3 = wait(lambda: (lambda s: s if s.get("pid") not in (pid1, None) else None)(status()), 60)
check("실행기를 강제로 끄면 감시기가 다시 켬", bool(s3), f"{pid1} → {(s3 or {}).get('pid')}")

folder = (status().get("folder") or "")
check("계좌 기록 폴더", folder.startswith("paper-"), folder)
# 계획은 '마지막으로 완성된 거래일 저녁'인 것처럼 계산(장 마감 직후엔 오늘 시세가 아직이라 계획 대신 지연 알림이 정상이므로)
import datetime as dt                                           # noqa: E402
import holidays                                                 # noqa: E402
d = dt.date.today() - dt.timedelta(days=1)
kr = holidays.KR(years=[d.year - 1, d.year])
while d.weekday() >= 5 or d in kr or (d.month, d.day) in ((12, 31), (5, 1)):
    d -= dt.timedelta(days=1)
pid2 = status().get("pid")
with open(AH / ".env", "a", encoding="utf-8") as fh:
    fh.write(f"LIVE_NOW={d}T18:00\n")
wait(lambda: (lambda s: s if s.get("pid") not in (pid2, None) else None)(status()), 120)
c, r = call("/api/action", {"name": "plan"})
check("계획 만들기 버튼", c == 200 and r.get("ok"), r.get("msg", ""))
pdir = AH / "data" / folder / "plans"
svc = AH / "data" / "logs" / "svc-autotrade.log"
n0 = len(read(svc).splitlines()) if svc.exists() else 0


def done():
    p = sorted(pdir.glob("20*.json")) if pdir.exists() else []
    if p:
        return ("plan", p)
    tail = read(svc).splitlines()[n0:] if svc.exists() else []
    if any("계획 없음" in x for x in tail):
        return ("none", [])
    return None


t0 = time.time()
res = wait(done, 1800, 10)
kind, plan = res if res else ("timeout", [])
check("LOCAL SERVICE 계정으로 계획 계산(시세·실적·모델) 끝", kind == "plan", f"{kind} · {time.time() - t0:.0f}초 · 기준 {d}")
if plan:
    d2 = json.loads(plan[-1].read_text(encoding="utf-8"))
    print(f"    기준일 {d2.get('asof')} · 다음 {d2.get('next')} · 매수 후보 {len(d2.get('orders') or [])} · 예비 {len(d2.get('backups') or [])}"
          f" · 보유 {len(d2.get('positions') or [])} · 쉬는 돈 {d2.get('kr_idle')} · 실적 자료 {(d2.get('fund') or {}).get('with')}/{(d2.get('fund') or {}).get('cands')}")
    check("계획 내용", d2.get("asof") == str(d) and isinstance(d2.get("orders"), list), str(d2.get("asof")))
logs = sorted((AH / "data" / folder / "logs").glob("plan_*.log"))
if logs:
    txt = logs[-1].read_text(encoding="utf-8", errors="replace")
    n_tb = txt.count("Traceback")
    print(f"    계획 기록: {len(txt.splitlines())}줄 · 오류 흔적 {n_tb}개")
    if n_tb or not plan:
        for line in txt.splitlines()[-60:]:              # 공개 기록: 오류·상태 줄만(종목이 든 주문표 글은 빼고)
            if re.search(r'Traceback|Error|File "|^\s*!|^\s*·|지연|없음', line):
                print("    | " + re.sub(r"\d{6}", "######", line)[:200])
# 멈춤·시작 버튼이 실행기에 몇 초 안에 반영되는지(실행기가 증권사 연결을 기다리는 중이어도)
def halt_is(v):
    c_, ov_ = call("/api/overview")
    return ((ov_ or {}).get("live") or {}).get("halt") is v


for cmd_, want in (("resume", False), ("halt", True)):
    t1 = time.time()
    c, r = call("/api/action", {"name": cmd_})
    ok_ = wait(lambda: halt_is(want), 30, 1)
    check(f"[{'자동매매 시작' if cmd_ == 'resume' else '멈춤'}] 버튼이 실행기에 반영", bool(ok_), f"{time.time() - t1:.0f}초")
# 주문 시험 버튼: (가짜 키라 실패가 정상) 4분 안에 답이 오고, 결과가 점검 목록에 남음
t1 = time.time()
c, r = call("/api/action", {"name": "order_test"}, tmo=300)
c2, ov2 = call("/api/overview")
ck = (((ov2 or {}).get("env") or {}).get("checks") or {}).get("order_test")
check("[주문 시험] 버튼 결과가 오고 점검 목록에 남음", c == 200 and bool(r.get("msg")) and ck is not None and ck.get("ok") is r.get("ok"),
      f"{time.time() - t1:.0f}초 · ok={r.get('ok')} · 마지막 줄: {(r.get('msg') or '').strip().splitlines()[-1][:80] if r.get('msg') else ''}")
c, lg = call("/api/logs?kind=error&n=50")
print(f"    터미널 '오류' 기록 {len((lg or {}).get('lines') or [])}줄")
print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
sys.exit(1 if FAIL else 0)
