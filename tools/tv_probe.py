"""트레이딩뷰 시세 점검: 장중 시세가 실시간인지·지연인지, 오늘 봉(시가·고가·저가·현재가·거래량)을 주는지,
브라우저(깃허브 페이지)에서 직접 불러올 수 있는지(CORS) 확인합니다. Actions → check → what=tv"""
import json
import time

import requests

COLS = ["open", "high", "low", "close", "volume", "change", "update_mode", "type", "exchange"]
SETS = {"america": ["NASDAQ:AAPL", "NYSE:RS", "NASDAQ:NVDA", "NYSE:HLT"],
        "korea": ["KRX:005930", "KRX:003490", "KRX:000660", "KRX:251970"]}
ORIGIN = "https://namnyange-prog.github.io"


def scan(mk, tickers, cols):
    r = requests.post(f"https://scanner.tradingview.com/{mk}/scan",
                      data=json.dumps({"symbols": {"tickers": tickers}, "columns": cols}),
                      headers={"Origin": ORIGIN, "Content-Type": "text/plain"}, timeout=20)
    return r


def main():
    print("시각(UTC):", time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))
    snap = {}
    for mk, tk in SETS.items():
        r = scan(mk, tk, COLS)
        print(f"\n[{mk}] HTTP {r.status_code} · CORS 허용: {r.headers.get('access-control-allow-origin')}")
        for row in r.json().get("data", []):
            print("  ", row["s"], dict(zip(COLS, row["d"])))
            snap[row["s"]] = row["d"]
    # 실시간 여부: 60초 뒤 같은 값을 다시 받아 바뀌는지
    time.sleep(60)
    print("\n60초 뒤:")
    for mk, tk in SETS.items():
        for row in scan(mk, tk, COLS).json().get("data", []):
            a, b = snap.get(row["s"]), row["d"]
            print("  ", row["s"], "현재가", a[3], "→", b[3], "· 거래량", a[4], "→", b[4], "· 모드", b[6])
    # 추가로 쓸 만한 열이 있는지(실패해도 무시)
    for extra in (["average_volume_30d_calc", "average_volume_10d_calc", "relative_volume_10d_calc"], ["time", "update_time"],
                  ["premarket_close", "premarket_change", "premarket_volume"], ["postmarket_close", "postmarket_change", "postmarket_volume"],
                  ["overnight_close"], ["overnight_change"], ["overnight_volume"], ["night_close"], ["extended_hours_close"],
                  ["market_session"], ["session"], ["current_session"], ["is_overnight"], ["last_price"], ["lp"]):
        r = scan("america", ["NASDAQ:AAPL", "NYSE:RS"], extra)
        print("\n열 시험", extra, "→ HTTP", r.status_code, r.text[:300])


if __name__ == "__main__":
    main()
