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


def call(path, body=None):
    h = {"X-TT": "1", "Origin": URL, "Content-Type": "application/json"}
    req = urllib.request.Request(URL + path, data=None if body is None else json.dumps(body).encode(), headers=h,
                                 method="GET" if body is None else "POST")
    try:
        with op.open(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}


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
c, r = call("/api/action", {"name": "plan"})
check("계획 만들기 버튼", c == 200 and r.get("ok"), r.get("msg", ""))
pdir = AH / "data" / folder / "plans"
t0 = time.time()
plan = wait(lambda: sorted(p for p in pdir.glob("20*.json")) if pdir.exists() else None, 2400, 15)
check("LOCAL SERVICE 계정으로 계획 계산 끝", bool(plan), f"{time.time() - t0:.0f}초")
if plan:
    d = json.loads(plan[-1].read_text(encoding="utf-8"))
    print(f"    기준일 {d.get('asof')} · 다음 {d.get('next')} · 매수 후보 {len(d.get('orders') or [])} · 예비 {len(d.get('backups') or [])}"
          f" · 보유 {len(d.get('positions') or [])} · 쉬는 돈 {d.get('kr_idle')} · 실적 자료 {'있음' if d.get('fund') else '없음'}")
    check("계획 내용", bool(d.get("asof")) and isinstance(d.get("orders"), list))
logs = sorted((AH / "data" / folder / "logs").glob("plan_*.log"))
if logs:
    txt = logs[-1].read_text(encoding="utf-8", errors="replace")
    n_tb = txt.count("Traceback")
    print(f"    계획 기록: {len(txt.splitlines())}줄 · 오류 흔적 {n_tb}개")
    if n_tb or not plan:
        for line in txt.splitlines()[-25:]:
            print("    | " + re.sub(r"\d{6}", "######", line)[:200])
c, lg = call("/api/logs?kind=error&n=50")
print(f"    터미널 '오류' 기록 {len((lg or {}).get('lines') or [])}줄")
print(f"\n결과: 실패 {len(FAIL)}개" + (" → " + ", ".join(FAIL) if FAIL else " — 모두 통과"))
sys.exit(1 if FAIL else 0)
