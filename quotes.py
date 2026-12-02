# -*- coding: utf-8 -*-
"""현재가(실시간·지연) 조회.

PC 앱(서버)에서는 실시간 출처를 씁니다:
  한국 = 네이버 증권 실시간 시세(지연 0), 미국 = 야후 파이낸스(정규장 실시간 체결가)
둘 다 안 되면 트레이딩뷰 공개 스캐너(미국 15분·한국 20분 지연)로 대신합니다.
휴대폰 웹앱(GitHub Pages)은 브라우저에서 직접 부를 수 있는 트레이딩뷰 스캐너를 쓰고,
'시세 중계 주소'(tools/quote_worker.js 를 Cloudflare Workers 등에 올린 주소)를 넣으면 실시간으로 바뀝니다.

돌려주는 모양: {종목: {"price": 현재가, "chg": 전일 대비 %, "time": ISO 시각, "delay": 지연(분), "src": 출처}}
"""
from __future__ import annotations

import json
import re
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
_CACHE: dict = {}          # (시장, 종목) -> (받은 시각, 값)
TTL = 10.0                 # 같은 종목을 10초 안에 다시 물으면 저장해 둔 값


def _num(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


def naver_kr(codes: list) -> dict:
    out = {}
    for i in range(0, len(codes), 50):
        part = codes[i:i + 50]
        r = requests.get("https://polling.finance.naver.com/api/realtime/domestic/stock/" + ",".join(part), headers=UA, timeout=8)
        r.raise_for_status()
        for d in (r.json().get("datas") or []):
            p = _num(d.get("closePrice"))
            if not p:
                continue
            ratio = _num(d.get("fluctuationsRatio"))
            if ratio is not None and str((d.get("compareToPreviousPrice") or {}).get("code")) in ("4", "5"):
                ratio = -abs(ratio)
            out[str(d.get("itemCode"))] = {"price": p, "chg": ratio, "time": d.get("localTradedAt"),
                                           "state": d.get("marketStatus"), "delay": 0, "src": "네이버"}
    return out


def yahoo_us(syms: list) -> dict:
    out = {}
    for i in range(0, len(syms), 20):
        part = syms[i:i + 20]
        r = requests.get("https://query1.finance.yahoo.com/v7/finance/spark",
                         params={"symbols": ",".join(part), "range": "1d", "interval": "1d"}, headers=UA, timeout=8)
        r.raise_for_status()
        for res in (r.json().get("spark") or {}).get("result") or []:
            try:
                m = res["response"][0]["meta"]
            except (KeyError, IndexError, TypeError):
                continue
            p, pc = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
            if not p:
                continue
            out[str(res.get("symbol"))] = {"price": float(p), "chg": (p / pc - 1) * 100 if pc else None,
                                           "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(m.get("regularMarketTime") or 0)) + "Z",
                                           "delay": 0, "src": "야후"}
    return out


def tv_scan(tickers: dict) -> dict:
    """tickers: {종목: 'NASDAQ:AAPL'} → 트레이딩뷰 공개 스캐너(지연)."""
    if not tickers:
        return {}
    body = {"symbols": {"tickers": list(tickers.values()), "query": {"types": []}},
            "columns": ["close", "change", "update_mode"]}
    r = requests.post("https://scanner.tradingview.com/global/scan", data=json.dumps(body),
                      headers={**UA, "Content-Type": "text/plain;charset=UTF-8"}, timeout=8)
    r.raise_for_status()
    back = {v: k for k, v in tickers.items()}
    out = {}
    for row in r.json().get("data") or []:
        sym = back.get(row.get("s"))
        d = row.get("d") or []
        if sym is None or not d or d[0] is None:
            continue
        mode = str(d[2] if len(d) > 2 else "")
        m = re.search(r"(\d+)$", mode)
        out[sym] = {"price": float(d[0]), "chg": d[1], "delay": int(m.group(1)) // 60 if m and "delayed" in mode else 0,
                    "src": "트레이딩뷰"}
    return out


def get_quotes(market: str, syms: list, tv: dict | None = None) -> dict:
    """syms: 화면 종목 코드(한국 6자리, 미국 티커). tv: {종목: 트레이딩뷰 심볼}(대체 경로용)."""
    syms = [s for s in dict.fromkeys(str(x).strip() for x in syms) if s][:120]
    now = time.time()
    out, need = {}, []
    for s in syms:
        hit = _CACHE.get((market, s))
        if hit and now - hit[0] < TTL:
            out[s] = hit[1]
        else:
            need.append(s)
    if need:
        got = {}
        try:
            if market == "kr":
                got = naver_kr([s for s in need if re.fullmatch(r"\d{6}", s)])
            else:
                ys = {s: s.replace(".", "-") for s in need}
                raw = yahoo_us(list(ys.values()))
                got = {s: raw[y] for s, y in ys.items() if y in raw}
        except Exception:  # noqa: BLE001
            got = {}
        miss = [s for s in need if s not in got]
        if miss:
            tvmap = {s: (tv or {}).get(s) or (f"KRX:{s}" if market == "kr" else None) for s in miss}
            tvmap = {s: t for s, t in tvmap.items() if t}
            try:
                got.update(tv_scan(tvmap))
            except Exception:  # noqa: BLE001
                pass
        for s, v in got.items():
            _CACHE[(market, s)] = (now, v)
            out[s] = v
    return out


# ── 홈 화면 시세판: 환율·주요 지수·비트코인 ──
BOARD = [  # (키, 트레이딩뷰 심볼, 야후 심볼(대체 경로))
    ("usdkrw", "FX_IDC:USDKRW", "KRW=X"),
    ("kospi", "KRX:KOSPI", "^KS11"),
    ("kosdaq", "KRX:KOSDAQ", "^KQ11"),
    ("spx", "SP:SPX", "^GSPC"),
    ("ixic", "NASDAQ:IXIC", "^IXIC"),
    ("btc", "BITSTAMP:BTCUSD", "BTC-USD"),
    ("btckrw", "UPBIT:BTCKRW", "BTC-KRW"),
]
_BOARD: dict = {}


def market_board() -> dict:
    """{키: {price, chg, delay, src}}. 트레이딩뷰(지수 일부 10~15분 지연)를 먼저, 빠진 것은 야후로. 10초 캐시."""
    now = time.time()
    if _BOARD.get("t", 0) > now - 10:
        return _BOARD["v"]
    out = {}
    try:
        out = tv_scan({k: tv for k, tv, _ in BOARD})
    except Exception:  # noqa: BLE001
        out = {}
    miss = [(k, y) for k, _, y in BOARD if k not in out]
    if miss:
        try:
            got = yahoo_us([y for _, y in miss])
            for k, y in miss:
                if y in got:
                    out[k] = got[y]
        except Exception:  # noqa: BLE001
            pass
    if out:
        _BOARD.update(t=now, v=out)
    return out
