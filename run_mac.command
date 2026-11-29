#!/bin/bash
cd "$(dirname "$0")"
export PYTHONUTF8=1
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
"$PY" start.py "$@"
status=$?
if [ $status -ne 0 ]; then
  echo
  echo "문제가 생기면 trend_data/logs/app.log 파일을 보여 주세요."
  read -n 1 -s -r -p "아무 키나 누르면 닫힙니다"
fi
