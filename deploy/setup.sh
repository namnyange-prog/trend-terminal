#!/usr/bin/env bash
# 서버 설치·업데이트(install.sh가 부름). 직접 실행해도 됨: bash deploy/setup.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
AH="$HOME/autotrade"
step() { echo; echo "▶ $*"; }

step "1/6 기본 패키지(파이썬·Caddy)"
sudo apt-get update -y -qq >/dev/null
sudo apt-get install -y -qq python3 python3-venv python3-pip git curl tzdata >/dev/null
if ! command -v caddy >/dev/null; then
  if ! sudo apt-get install -y -qq caddy >/dev/null 2>&1; then          # 22.04 등 기본 저장소에 없으면 Caddy 공식 저장소
    sudo apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https gnupg >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    sudo apt-get update -y -qq >/dev/null && sudo apt-get install -y -qq caddy >/dev/null
  fi
fi

step "2/6 시간대·시계·스왑"
sudo timedatectl set-timezone Asia/Seoul || true
sudo timedatectl set-ntp true || true
if [ ! -f /swapfile ]; then
  if sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  else
    echo "  (스왑을 만들지 못했습니다 — 메모리 2GB 이상이면 그대로 써도 됩니다)"
  fi
fi

step "3/6 파이썬 환경(몇 분)"
[ -d "$REPO/.venv" ] || python3 -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
mkdir -p "$AH"; chmod 700 "$AH"
[ -f "$AH/.env" ] || cp "$REPO/deploy/autotrade.env.example" "$AH/.env"
chmod 600 "$AH/.env"

step "4/6 서비스(실행기·대시보드)"
for unit in autotrade trend-dashboard; do
  sed -e "s#__USER__#$USER#g" -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/$unit.service" | sudo tee /etc/systemd/system/$unit.service >/dev/null
done
NEWPW=""
if [ ! -f "$AH/dashboard.json" ]; then
  NEWPW=$(AUTOTRADE_HOME="$AH" "$REPO/.venv/bin/python" "$REPO/tools/dashboard.py" password | sed -n 's/^새 비밀번호: //p')
fi
sudo systemctl daemon-reload
sudo systemctl enable -q autotrade trend-dashboard
sudo systemctl restart autotrade trend-dashboard

step "5/6 HTTPS 주소(인증서 자동)"
IP=$(curl -fsS --max-time 8 https://checkip.amazonaws.com || curl -fsS --max-time 8 https://api.ipify.org || true)
IP=$(echo "$IP" | tr -d '[:space:]')
HOST=""
if [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  HOST="$(echo "$IP" | tr . -).sslip.io"
  printf '%s {\n\tencode gzip\n\treverse_proxy 127.0.0.1:8787\n\theader Strict-Transport-Security "max-age=31536000"\n}\n' "$HOST" | sudo tee /etc/caddy/Caddyfile >/dev/null
  sudo systemctl enable -q caddy
  sudo systemctl restart caddy
  OK=""
  for _ in $(seq 1 24); do
    if curl -fsS --max-time 5 "https://$HOST/api/me" >/dev/null 2>&1; then OK=1; break; fi
    sleep 5
  done
fi

step "6/6 확인"
sleep 2
systemctl is-active --quiet autotrade && echo "  ✓ 실행기 작동(키를 넣기 전에는 '설정 필요'로 기다림)" || echo "  ✗ 실행기 — sudo journalctl -u autotrade -n 50"
systemctl is-active --quiet trend-dashboard && echo "  ✓ 대시보드 작동" || echo "  ✗ 대시보드 — sudo journalctl -u trend-dashboard -n 50"
echo
echo "══════════════════════════════════════════════════════"
if [ -n "$HOST" ] && [ -n "${OK:-}" ]; then
  echo "  대시보드:  https://$HOST"
elif [ -n "$HOST" ]; then
  echo "  대시보드:  https://$HOST   (아직 안 열림)"
  echo "  → Lightsail 콘솔 → 이 서버 → 네트워킹 → IPv4 방화벽에 'HTTPS(443)' 규칙 추가"
  echo "    (HTTP 80도 열려 있어야 인증서를 받음) → 1~2분 뒤 주소를 다시 여세요."
  echo "    그래도 안 되면: sudo systemctl restart caddy; sudo journalctl -u caddy -n 30"
else
  echo "  서버 공인 IP를 찾지 못했습니다. 고정 IP를 붙였는지 확인 뒤 다시 실행하세요."
fi
if [ -n "$NEWPW" ]; then
  echo "  비밀번호:  $NEWPW"
  echo "  (지금 한 번만 보입니다. 잊으면: cd $REPO && .venv/bin/python tools/dashboard.py password && sudo systemctl restart trend-dashboard)"
else
  echo "  비밀번호:  예전 것 그대로(잊었으면 위 명령으로 새로 만들기)"
fi
echo "  다음: 대시보드 → '연결·설정' 탭에서 키 입력 → 점검 → [자동매매 시작]"
echo "══════════════════════════════════════════════════════"
