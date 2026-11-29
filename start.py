#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""추세추종 터미널 실행기 — 필요한 패키지를 확인해 없거나 너무 오래됐으면 설치한 뒤 앱을 엽니다.
run_windows.bat / run_mac.command 가 이 파일을 실행합니다. 직접 실행해도 됩니다: python start.py"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# (불러올 이름, 설치 이름, 최소 버전)
NEED = [("pandas", "pandas", (2, 0)), ("numpy", "numpy", (1, 24)), ("yfinance", "yfinance", (1, 0)),
        ("requests", "requests", (2, 28)), ("pyarrow", "pyarrow", (14, 0)), ("curl_cffi", "curl_cffi", (0, 11))]


def _ver(dist: str):
    try:
        from importlib.metadata import version
        parts = []
        for x in version(dist).split(".")[:3]:
            num = "".join(ch for ch in x if ch.isdigit())
            parts.append(int(num) if num else 0)
        return tuple(parts)
    except Exception:  # noqa: BLE001
        return None


def problems() -> list:
    out = []
    for mod, dist, least in NEED:
        if importlib.util.find_spec(mod) is None:
            out.append((dist, "없음"))
            continue
        v = _ver(dist)
        if v is not None and v < least:
            out.append((dist, ".".join(map(str, v)) + " (오래됨)"))
    return out


def pip_install() -> bool:
    base = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade",
            "-r", str(HERE / "requirements.txt")]
    print("  필요한 패키지를 설치합니다. 처음 한 번만 1~3분 걸립니다…\n", flush=True)
    for extra in ([], ["--user"]):
        try:
            if subprocess.call(base + extra) == 0:
                return True
        except OSError:
            pass
    return False


def main() -> int:
    if sys.version_info < (3, 9):
        print(f"Python {sys.version.split()[0]}은(는) 너무 오래됐습니다. python.org에서 3.11 이상을 설치하세요.")
        return 1
    bad = problems()
    if bad:
        print("  준비가 필요한 패키지: " + ", ".join(f"{d}({why})" for d, why in bad), flush=True)
        if not pip_install() or problems():
            print("\n  패키지 설치에 실패했습니다. 인터넷 연결을 확인하고 다시 실행하세요.\n"
                  "  직접 설치하려면 이 폴더에서:  python -m pip install -r requirements.txt")
            return 1
        print("\n  설치 완료. 앱을 시작합니다.\n", flush=True)
    os.chdir(HERE)
    sys.path.insert(0, str(HERE))
    import trend_app   # noqa: E402
    return trend_app.run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
