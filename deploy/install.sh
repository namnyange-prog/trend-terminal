#!/usr/bin/env bash
# 자동매매 터미널 한 줄 설치(우분투 24.04 서버에서):
#   curl -fsSL https://raw.githubusercontent.com/namnyange-prog/trend-terminal/main/deploy/install.sh | bash
# 다시 실행하면 최신 코드로 업데이트합니다(설정·기록·비밀번호는 그대로).
set -euo pipefail
DIR="$HOME/trend-terminal"
echo "▶ 저장소 받기"
sudo apt-get update -y -qq >/dev/null
sudo apt-get install -y -qq git curl >/dev/null
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull -q --ff-only; else git clone -q https://github.com/namnyange-prog/trend-terminal.git "$DIR"; fi
exec bash "$DIR/deploy/setup.sh"
