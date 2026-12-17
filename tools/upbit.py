# -*- coding: utf-8 -*-
"""업비트 Open API 최소 클라이언트 — 비트코인 몫(원화 마켓 KRW-BTC)용.

키는 서버의 .env(UPBIT_ACCESS_KEY, UPBIT_SECRET_KEY)에서만 읽습니다. 주문 API는 업비트에 등록한 서버 IP에서만 됩니다.
업비트에는 모의투자가 없어서, 실행기는 KIS_ENV=paper인 동안 업비트 주문을 내지 않고 '냈을 주문'만 알립니다.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from urllib.parse import unquote, urlencode

import requests

BASE = "https://api.upbit.com"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class UpbitError(RuntimeError):
    pass


class Upbit:
    def __init__(self, access: str, secret: str):
        self.access, self.secret = access, secret
        self.s = requests.Session()

    def _jwt(self, params: dict | None) -> str:
        payload = {"access_key": self.access, "nonce": str(uuid.uuid4())}
        if params:
            q = unquote(urlencode(params, doseq=True)).encode()
            payload["query_hash"] = hashlib.sha512(q).hexdigest()
            payload["query_hash_alg"] = "SHA512"
        head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = _b64(json.dumps(payload, separators=(",", ":")).encode())
        sig = _b64(hmac.new(self.secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
        return f"{head}.{body}.{sig}"

    def _call(self, method: str, path: str, params: dict | None = None, auth: bool = True):
        for attempt in range(3):
            h = {"Authorization": f"Bearer {self._jwt(params)}"} if auth else {}
            try:
                if method == "GET":
                    r = self.s.get(BASE + path, params=params, headers=h, timeout=10)
                else:
                    h["Content-Type"] = "application/json"
                    r = self.s.post(BASE + path, data=json.dumps(params), headers=h, timeout=10)
            except requests.RequestException as e:
                if attempt == 2:
                    raise UpbitError(type(e).__name__) from e
                time.sleep(1 + attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1 + attempt)
                continue
            d = r.json()
            if isinstance(d, dict) and "error" in d:
                raise UpbitError(f"{d['error'].get('name')}: {d['error'].get('message')}")
            return d
        raise UpbitError("재시도 초과")

    def balances(self) -> dict:
        """{통화: (보유량, 평균단가)} — 주문 대기 중인 양(locked)도 보유량에 더함."""
        out = {}
        for a in self._call("GET", "/v1/accounts"):
            out[a["currency"]] = (float(a["balance"]) + float(a.get("locked") or 0), float(a.get("avg_buy_price") or 0))
        return out

    def price(self, market: str = "KRW-BTC") -> float:
        d = self._call("GET", "/v1/ticker", {"markets": market}, auth=False)
        return float(d[0]["trade_price"])

    def buy_krw(self, krw: float, market: str = "KRW-BTC") -> dict:
        """시장가 매수(원화 금액). 최소 주문 5,000원."""
        return self._call("POST", "/v1/orders", {"market": market, "side": "bid", "ord_type": "price", "price": str(int(krw))})

    def sell(self, volume: float, market: str = "KRW-BTC") -> dict:
        """시장가 매도(수량)."""
        return self._call("POST", "/v1/orders", {"market": market, "side": "ask", "ord_type": "market", "volume": f"{volume:.8f}"})

    def daily_closes(self, market: str = "KRW-BTC", n: int = 400) -> list[tuple[str, float]]:
        """일봉 종가(오전 9시 마감 기준, 오래된 것부터). 비트코인 신호의 예비 자료."""
        out, to = [], None
        while len(out) < n:
            p = {"market": market, "count": 200}
            if to:
                p["to"] = to
            d = self._call("GET", "/v1/candles/days", p, auth=False)
            if not d:
                break
            out.extend((x["candle_date_time_kst"][:10], float(x["trade_price"])) for x in d)
            to = d[-1]["candle_date_time_utc"].replace("T", " ")
            time.sleep(0.2)
        return sorted(set(out))
