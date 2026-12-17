#!/usr/bin/env bash
# 우분투 서버에서 한 번 실행: bash deploy/setup.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git tzdata
sudo timedatectl set-timezone Asia/Seoul || true
sudo timedatectl set-ntp true || true                      # 시계 자동 맞춤(주문 시각이 정확해야 함)
if [ ! -f /swapfile ]; then                                # 계획 계산 때 메모리 여유(2GB 스왑, 실측 최대 약 0.8GB)
  if sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  else
    echo "  (스왑을 만들지 못했습니다 — 메모리 2GB 이상이면 그대로 써도 됩니다)"
  fi
fi
python3 -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
mkdir -p "$HOME/autotrade"
if [ ! -f "$HOME/autotrade/.env" ]; then
  cp "$REPO/deploy/autotrade.env.example" "$HOME/autotrade/.env"
fi
chmod 700 "$HOME/autotrade"; chmod 600 "$HOME/autotrade/.env"
sed -e "s#__USER__#$USER#g" -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/autotrade.service" | sudo tee /etc/systemd/system/autotrade.service >/dev/null
sudo systemctl daemon-reload
echo
echo "설치 끝. 다음 순서:"
echo "  1) nano ~/autotrade/.env  로 키를 채우기"
echo "  2) cd $REPO && .venv/bin/python tools/autotrade.py check --order   (연결·주문 시험)"
echo "  3) .venv/bin/python tools/autotrade.py plan                       (첫 계획, 10~20분)"
echo "  4) sudo systemctl enable --now autotrade                          (상주 시작)"
echo "  상태: sudo systemctl status autotrade · 기록: journalctl -u autotrade -f"
