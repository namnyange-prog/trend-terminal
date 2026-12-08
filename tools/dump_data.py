"""배포된 웹앱의 데이터 파일을 받아 실행 기록(log)에 압축해서 찍습니다.

카드뉴스·리포트를 만들 때, 배포본과 똑같은 숫자를 쓰기 위한 점검용 도구입니다.
사용: python tools/dump_data.py <사이트 주소> <경로1,경로2,...>
  예) python tools/dump_data.py https://x.github.io/trend-terminal/ data/kr/results.json,data/kr/c/003490.json
기록에는 파일마다 'DUMP <경로> <조각번호>/<조각수> <base64(gzip)>' 줄이 찍힙니다.
"""
import base64
import gzip
import sys

import requests

CHUNK = 3000


def main() -> int:
    base = sys.argv[1].rstrip("/") + "/"
    paths = [p.strip() if p.strip().startswith("http") else p.strip().lstrip("/") for p in sys.argv[2].split(",") if p.strip()]
    bad = 0
    for p in paths:
        if p.startswith("http"):            # 외부 주소: 내용 대신 상태·크기만(접근 점검용)
            try:
                r = requests.get(p, timeout=60, stream=True)
                print(f"URL {p} → HTTP {r.status_code} · {r.headers.get('Content-Length')} bytes · {r.headers.get('Content-Type')}")
            except Exception as e:  # noqa: BLE001
                print(f"URL {p} → 실패 {e!r}")
            continue
        try:
            r = requests.get(base + p, timeout=30)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {p} {e}")
            bad += 1
            continue
        blob = base64.b64encode(gzip.compress(r.content, 9)).decode()
        parts = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)] or [""]
        for i, part in enumerate(parts, 1):
            print(f"DUMP {p} {i}/{len(parts)} {part}")
        print(f"OK {p} {len(r.content)} bytes")
    return 1 if bad == len(paths) else 0


if __name__ == "__main__":
    sys.exit(main())
