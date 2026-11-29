@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "PY="
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PY=python"
if not defined PY py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY (
  echo.
  echo  [!] Python 3.9 이상을 찾지 못했습니다.
  echo      https://www.python.org/downloads/ 에서 설치하세요.
  echo      설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하고, 이 파일을 다시 실행하세요.
  echo.
  pause
  exit /b 1
)
%PY% start.py %*
if errorlevel 1 (
  echo.
  echo  문제가 생기면 trend_data\logs\app.log 파일을 보여 주세요.
  pause
)
