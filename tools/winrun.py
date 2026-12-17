# -*- coding: utf-8 -*-
"""윈도우 PC용 감시기 — 자동매매 실행기와 대시보드를 띄우고, 꺼지면 다시 켭니다.

윈도우 '작업 스케줄러'가 컴퓨터가 켜질 때(로그인 전에도) 이 파일을 실행합니다(deploy/windows/install.ps1이 등록).
리눅스 서버의 systemd(Restart=always)와 같은 역할입니다.

폴더(설치 기본값)
  C:\\TrendTerminal\\app        이 저장소(코드)
  C:\\TrendTerminal\\python     이 프로그램 전용 파이썬(+패키지)
  C:\\TrendTerminal\\autotrade  설정(.env)·기록 — AUTOTRADE_HOME

  · 이 감시기가 꺼지면(작업 끝내기·업데이트) 자식 프로세스도 같이 꺼지도록 윈도우 Job 개체에 묶습니다.
  · 실행기가 3으로 끝나면(설정이 바뀜·다시 읽기) 곧바로, 그 밖엔 5초 뒤(연달아 죽으면 최대 60초 뒤) 다시 켭니다.
  · 자식 출력은 autotrade\\data\\logs\\svc-*.log 에 남깁니다(5MB 넘으면 하나 돌려 씀).
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
BASE = APP.parent
HOME = Path(os.environ.get("AUTOTRADE_HOME", str(BASE / "autotrade")))
LOGS = HOME / "data" / "logs"
KST = dt.timezone(dt.timedelta(hours=9))


def venv_python() -> str:
    for p in (BASE / "python" / "python.exe", BASE / "venv" / "Scripts" / "python.exe", BASE / "venv" / "bin" / "python"):
        if p.exists():
            return str(p)
    return sys.executable


def say(msg: str) -> None:
    line = f"{dt.datetime.now(KST):%Y-%m-%d %H:%M:%S} {msg}"
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "svc-runner.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def kill_with_me():
    """윈도우: 이 프로세스가 죽으면 자식(과 그 자식)도 함께 끝나게 하는 Job 개체. 실패하면 None."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        info = EXT()
        info.Basic.LimitFlags = 0x2000                          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            say(f"Job 개체 설정 실패(계속): {ctypes.get_last_error()}")
            return None
        # 감시기 자신을 넣어 두면 이후 띄우는 자식·손자(venv 파이썬이 다시 띄우는 진짜 파이썬)까지 모두 같은 Job에 들어감
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            say(f"Job 개체 넣기 실패(계속): {ctypes.get_last_error()}")
            return None
        return job
    except Exception as e:                                       # noqa: BLE001
        say(f"Job 개체 만들기 실패(계속): {e!r}")
        return None


def rotate(f: Path) -> None:
    try:
        if f.exists() and f.stat().st_size > 5_000_000:
            old = f.with_suffix(".1.log")
            old.unlink(missing_ok=True)
            f.rename(old)
    except OSError:
        pass


def keep_running(name: str, args: list, job, stop: threading.Event) -> None:
    fails = 0
    while not stop.is_set():
        LOGS.mkdir(parents=True, exist_ok=True)
        out = LOGS / f"svc-{name}.log"
        rotate(out)
        env = dict(os.environ, AUTOTRADE_HOME=str(HOME), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        t0 = time.time()
        try:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"\n===== {dt.datetime.now(KST):%Y-%m-%d %H:%M:%S} 시작 =====\n")
                fh.flush()
                flags = 0x08000000 if os.name == "nt" else 0       # CREATE_NO_WINDOW
                p = subprocess.Popen([venv_python(), "-X", "utf8"] + args, cwd=str(APP), stdout=fh, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, env=env, creationflags=flags)
                rc = p.wait()
        except OSError as e:
            say(f"{name} 시작 실패: {e!r}")
            rc = -1
        ran = time.time() - t0
        fails = 0 if ran > 300 else fails + 1
        wait = 1 if rc == 3 else min(5 * (2 ** max(fails - 1, 0)), 60)
        say(f"{name} 끝남(코드 {rc}, {ran:.0f}초 동안) → {wait}초 뒤 다시 켬")
        stop.wait(wait)


def main() -> int:
    say(f"감시기 시작 · 코드 {APP} · 설정 {HOME} · 파이썬 {venv_python()}")
    job = kill_with_me()                       # 들고 있어야 함(닫히면 자식이 모두 끝남)
    say("자식 프로세스 묶기: " + ("됨" if job else "안 됨"))
    stop = threading.Event()
    tools = APP / "tools"
    th = [threading.Thread(target=keep_running, args=("autotrade", [str(tools / "autotrade.py"), "run"], job, stop), daemon=True),
          threading.Thread(target=keep_running, args=("dashboard", [str(tools / "dashboard.py"), "serve", "--port", "8787"], job, stop),
                           daemon=True)]
    for t in th:
        t.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop.set()
        return 0


if __name__ == "__main__":
    sys.exit(main())
