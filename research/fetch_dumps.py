"""연구 자료 받기: GitHub Actions 실행 기록에 찍힌 'BT_DUMP' 줄(압축 JSON)을 풀어 research/data/에 저장합니다.
(작업 환경에서 야후 접속이 막혀 있어도, 기록에 남은 수정 종가·백테스트 일별 자산으로 연구할 수 있게)

사용: python research/fetch_dumps.py   (gh 로그인 필요)
  prices.json  ← backtest 실행(opts=prices) job 154773064861: SPY·QQQ·TQQQ·SOXL·SOXX·MSTR·^NDX·KRW=X·국내 ETF 등 1995~2026-12-17
  kr2000.json  ← job 154834028403: 한국 돌파 몫 2000-12~2026-12-17, 지금 상장 종목만(생존 편향 있음), 일별 자산 포함
  kr2014a.json ← job 154836926569: 2014~2026-12-08, 상장폐지 종목 포함
  kr2014b.json ← job 154834019260: 2014~2026-12-08, 지금 상장 종목만
Actions 기록은 보관 기간(기본 90일)이 지나면 지워집니다. 그 뒤에는 backtest 작업을 다시 돌려 같은 덤프를 만드세요.
"""
import base64, gzip, json, re, subprocess
from pathlib import Path

REPO = "namnyange-prog/trend-terminal"
JOBS = {"prices": (154773064861, "prices"), "kr2000": (154834028403, "kr"), "kr2014a": (154836926569, "kr"), "kr2014b": (154834019260, "kr")}
out = Path(__file__).resolve().parent / "data"
out.mkdir(exist_ok=True)
for name, (job, tag) in JOBS.items():
    t = subprocess.run(["gh", "api", f"repos/{REPO}/actions/jobs/{job}/logs"], capture_output=True, text=True, check=True).stdout
    parts = {int(m.group(1)): m.group(3) for m in re.finditer(rf"BT_DUMP {tag} (\d+)/(\d+) (\S+)", t)}
    d = json.loads(gzip.decompress(base64.b64decode("".join(parts[i] for i in sorted(parts)))))
    (out / f"{name}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    print(name, "→", out / f"{name}.json")
