# 한 계좌 균형형 자동매매 — 서버 설치 안내

이 저장소는 공개입니다. 증권사 키, 계좌번호, 금액은 **서버의 `~/autotrade/.env`에만** 넣고 여기에는 절대 올리지 않습니다.

## 무엇이 돌아가나
한국투자증권 계좌 **하나**에서 모두 원화·국내 상장 상품으로 굴립니다. 모든 비중은 **그 시각 계좌 총평가액** 대비이고,
주문할 때마다 잔고를 다시 조회해 자본 크기를 새로 잡습니다(수익·손실·입출금이 바로 반영).

| 몫 | 비중 | 규칙 |
|---|---|---|
| 한국 돌파 | 45% | 개선안(실적 감소 종목 제외, 위험 4, 쉬는 돈은 월말에 금 200일선 위면 금 ETF·아니면 단기채 ETF) |
| S&P500 ETF(360750) | 35% | 매월 첫 거래일 비중 맞춤 |
| 금현물 ETF(411060) | 15% | 매월 첫 거래일 비중 맞춤 |
| 미국달러선물 ETF(261240) | 5% | 매월 첫 거래일 비중 맞춤 |

## 준비물
1. 한국투자증권: 자동매매 전용 계좌(사람이 직접 사는 종목과 섞지 않기), KIS Developers에서 **모의투자** 앱 키 발급, 나중에 실전 앱 키.
2. 텔레그램 봇 토큰·채팅 번호(지금 쓰는 것), DART 인증키.
3. 클라우드 서버: 우분투 22.04/24.04, 메모리 2GB 이상. 예: AWS Lightsail 서울.

## 설치
```bash
git clone https://github.com/namnyange-prog/trend-terminal.git
cd trend-terminal
bash deploy/setup.sh                 # 파이썬·패키지·서비스 설치, ~/autotrade/.env 만들기
nano ~/autotrade/.env                # 키 채우기(KIS_ENV=paper 그대로)
.venv/bin/python tools/autotrade.py check --order   # 연결 점검 + 모의 주문·취소 시험(장 시간 09:00~15:20에)
.venv/bin/python tools/autotrade.py plan            # 첫 계획(시세 처음 받는 데 10~20분)
sudo systemctl enable --now autotrade               # 상주 시작
journalctl -u autotrade -f                          # 기록 보기
```

## 단계
1. **모의투자 2~4주**: `KIS_ENV=paper`. 매일 텔레그램의 계획·체결·마감 보고가 모델과 맞는지 봅니다.
2. **소액 실전**: 실전 앱 키·계좌로 바꾸고 `KIS_ENV=real`, `ALLOW_REAL=yes`. 계좌에 소액만 넣거나 `CAPITAL_LIMIT=`(예: 5000000).
3. **전액**: `CAPITAL_LIMIT=0`.
설정을 바꾼 뒤에는 `sudo systemctl restart autotrade`.

## 텔레그램 명령
`/상태` `/계획` `/멈춤`(신규 매수·리밸런싱 중지, 손절·규칙 매도는 계속) `/재개`

## 업데이트
```bash
cd trend-terminal && git pull && sudo systemctl restart autotrade
```

규칙 기반 자동 주문 도구이며 투자 권유가 아닙니다. 백테스트 수치는 미래 수익을 보장하지 않습니다.
