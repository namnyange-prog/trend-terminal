# -*- coding: utf-8 -*-
"""한국투자증권 Open API(국내 주식) 최소 클라이언트 — 자동매매 실행기(tools/autotrade.py)용.

키·계좌번호는 서버의 .env에서만 읽고, 기록에 찍지 않습니다(이 저장소는 공개).
모의투자(paper)와 실전(real)은 주소·거래 코드(tr_id)·앱 키가 모두 다릅니다.
거래 코드는 2026년 공식 예제 기준(현금 매수 TTTC0012U · 매도 TTTC0011U · 정정취소 TTTC0013U, 모의는 앞 글자 V).
증권사가 바꿀 수 있으니 처음에는 반드시 모의투자에서 `python tools/autotrade.py check`로 확인합니다.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from pathlib import Path

import requests
from urllib3.exceptions import NewConnectionError

BASE = {"paper": "https://openapivts.koreainvestment.com:29443", "real": "https://openapi.koreainvestment.com:9443"}
TR = {  # (실전, 모의)
    "buy": ("TTTC0012U", "VTTC0012U"),
    "sell": ("TTTC0011U", "VTTC0011U"),
    "cancel": ("TTTC0013U", "VTTC0013U"),
    "balance": ("TTTC8434R", "VTTC8434R"),
    "fills": ("TTTC0081R", "VTTC0081R"),
    "psbl": ("TTTC8908R", "VTTC8908R"),
    "price": ("FHKST01010100", "FHKST01010100"),
    "holiday": ("CTCA0903R", "CTCA0903R"),      # 국내휴장일조회(모의투자 미지원 — 실패하면 실행기가 달력 라이브러리로 대신)
    # 미국 주식(MSTR 몫). 원화로 사려면 계좌에 '통합증거금' 신청이 되어 있어야 함(결제일에 자동 환전)
    "us_buy": ("TTTT1002U", "VTTT1002U"),
    "us_sell": ("TTTT1006U", "VTTT1001U"),
    "us_cancel": ("TTTT1004U", "VTTT1004U"),
    "us_bal": ("CTRP6504R", "VTRP6504R"),      # 체결기준현재잔고(보유·외화 예수금·환율)
    "us_psbl": ("TTTS3007R", "VTTS3007R"),     # 매수가능금액(통합증거금이면 원화 포함)
    "us_fills": ("TTTS3035R", "VTTS3035R"),
    "us_price": ("HHDFS00000300", "HHDFS00000300"),
}


def env_config() -> dict:
    """모의/실전 키 두 벌 중 KIS_ENV에 맞는 것(KIS_PAPER_* / KIS_REAL_*, 예전 이름 KIS_APP_KEY 등도 받음)."""
    e = os.environ
    env = e.get("KIS_ENV", "paper").strip() or "paper"
    p = "KIS_REAL_" if env == "real" else "KIS_PAPER_"
    g = lambda k, d="": (e.get(p + k) or e.get("KIS_" + k) or d).strip()  # noqa: E731
    cano = g("CANO").replace("-", "")
    prdt = g("PRDT", "01")
    if len(cano) == 10 and not e.get(p + "PRDT"):
        cano, prdt = cano[:8], cano[8:]
    c = {"env": env, "key": g("APP_KEY"), "secret": g("APP_SECRET"), "cano": cano[:8], "prdt": prdt or "01"}
    c["missing"] = [n for n, v in ((p + "APP_KEY", c["key"]), (p + "APP_SECRET", c["secret"]), (p + "CANO", c["cano"])) if not v]
    return c


_RATE_LOCK = threading.Lock()          # 같은 프로세스의 모든 연결(주 작업·손절 감시)이 호출 간격을 함께 지킴
_RATE_LAST = [0.0]
_LEDGER_LAST = [0.0]                    # 계좌 조회(잔고·주문가능·체결)는 증권사 '원장' 한도가 따로 있어 간격을 더 둠(EGW00215)
LEDGER = ("balance", "fills", "psbl", "us_bal", "us_psbl", "us_fills")
_TOKEN_LOCK = threading.Lock()


class KISError(RuntimeError):
    def __init__(self, code: str, msg: str, tr: str = ""):
        super().__init__(f"{tr} {code} {msg}".strip())
        self.code, self.msg, self.tr = code, msg, tr


def _not_sent(e: Exception) -> bool:
    """증권사에 닿기 전에 실패했는가(연결 자체가 안 됨) → 다시 보내도 같은 주문이 두 번 들어갈 수 없음."""
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    why = getattr(e.args[0], "reason", None) if e.args else None
    return isinstance(why, NewConnectionError)


def transient(e: Exception) -> bool:
    """잠깐의 장애(통신·호출 한도·토큰·증권사 서버)인가 → 다시 시도하면 되는 오류. 아니면 증권사가 내용을 보고 거절한 것."""
    if isinstance(e, requests.RequestException):
        return True
    if not isinstance(e, KISError):
        return False
    c = str(e.code)
    return c in ("NET", "RETRY", "TOKEN") or c.startswith("EGW") or (c.isdigit() and len(c) == 3)


class KIS:
    def __init__(self, env: str, appkey: str, appsecret: str, cano: str, prdt: str = "01", token_file: Path | None = None):
        if env not in BASE:
            raise ValueError("KIS_ENV는 paper 또는 real")
        self.env, self.key, self.secret = env, appkey, appsecret
        self.cano, self.prdt = cano.replace("-", "")[:8], (prdt or "01")
        self.base = BASE[env]
        self.gap = 0.55 if env == "paper" else 0.08          # 초당 호출 한도(모의 약 2회, 실전 약 20회)보다 여유 있게
        self.token_file = token_file
        self._tok, self._exp = "", 0.0
        self._tls = threading.local()          # 스레드마다 따로 연결(requests.Session은 스레드 간 공유가 안전하지 않음)

    @property
    def s(self) -> requests.Session:
        if not hasattr(self._tls, "s"):
            self._tls.s = requests.Session()
        return self._tls.s

    @classmethod
    def from_env(cls, token_file: Path | None = None) -> "KIS":
        c = env_config()
        if c["missing"]:
            raise KISError("CONFIG", "설정 없음: " + ", ".join(c["missing"]), "config")
        return cls(c["env"], c["key"], c["secret"], c["cano"], c["prdt"], token_file)

    # ───────────── 인증 ─────────────
    def _read_token_file(self) -> bool:
        if self.token_file and self.token_file.exists():
            try:
                for i in range(40):                          # 윈도우: 다른 프로세스가 막 바꿔 넣는 중이면 잠깐 막힘
                    try:
                        txt = self.token_file.read_text(encoding="utf-8")
                        break
                    except PermissionError:
                        if i == 39:
                            return False
                        time.sleep(0.05)
                d = json.loads(txt)
                if d.get("env") == self.env and d.get("key") == self.key[-6:] and time.time() < d["exp"] - 3600:
                    self._tok, self._exp = d["tok"], d["exp"]
                    return True
            except (ValueError, KeyError):
                pass
        return False

    def token(self) -> str:
        """접근 토큰(24시간). 파일에 두고 같이 씀 — 증권사는 발급을 1분에 1번으로 제한."""
        with _TOKEN_LOCK:
            if self._tok and time.time() < self._exp - 3600:
                return self._tok
            if self._read_token_file():
                return self._tok
            return self._issue()

    def renew(self) -> None:
        """장 시작 전에 새 토큰을 받아 둠(장중에 만료·재발급으로 주문이 늦지 않게). 실패하면 쓰던 토큰을 그대로 둠."""
        with _TOKEN_LOCK:
            self._issue(wait=False)

    def _issue(self, wait: bool = True) -> str:
            old, old_exp = self._tok, self._exp
            for attempt in range(3):
                try:
                    r = self.s.post(self.base + "/oauth2/tokenP",
                                    json={"grant_type": "client_credentials", "appkey": self.key, "appsecret": self.secret}, timeout=15)
                    d = r.json()
                    st = r.status_code
                except ValueError:
                    d, st = {}, r.status_code
                except requests.RequestException as e:
                    d, st = {"error_description": f"토큰 발급 통신 오류 {type(e).__name__}"}, "TOKEN"
                if "access_token" in d:
                    self._tok = d["access_token"]
                    self._exp = time.time() + float(d.get("expires_in", 86400))
                    if self.token_file:
                        tmp = self.token_file.with_suffix(".tmp")
                        tmp.write_text(json.dumps({"env": self.env, "key": self.key[-6:], "tok": self._tok, "exp": self._exp}), encoding="utf-8")
                        os.chmod(tmp, 0o600)
                        for i in range(40):                  # 윈도우: 읽는 중이면 잠깐 막힘
                            try:
                                os.replace(tmp, self.token_file)
                                break
                            except PermissionError:
                                if i == 39:
                                    raise
                                time.sleep(0.05)
                    return self._tok
                code = str(d.get("error_code", st))
                if old and time.time() < old_exp - 60 and wait:      # 새로 못 받아도 쓰던 토큰이 아직 살아 있으면 계속 씀
                    return old
                if code == "EGW00133" and attempt < 2 and wait:       # 1분에 1번 제한 → 기다렸다 다시(그사이 다른 곳이 받았으면 파일에서)
                    time.sleep(61)
                    if self._read_token_file():
                        return self._tok
                    continue
                raise KISError(code, str(d.get("error_description", "토큰 발급 실패")), "token")
            raise KISError("TOKEN", "토큰 발급 재시도 초과", "token")

    def _tr(self, name: str) -> str:
        return TR[name][0 if self.env == "real" else 1]

    def _req(self, method: str, path: str, tr: str, params: dict | None = None, body: dict | None = None, tr_cont: str = "") -> tuple[dict, dict]:
        order = tr in ("buy", "sell", "us_buy", "us_sell")            # 주문은 응답이 끊겨도 이미 접수됐을 수 있음 → 여기서 다시 보내지 않고 NET 오류로 알림
        fast = tr in ("us_price", "us_bal", "us_psbl")                # 해외 조회: 짧게 한 번만(모의투자 서버가 답을 안 주면 국내 매매·멈춤 명령이 밀리지 않게)
        for attempt in range(2 if fast else 4):
            with _RATE_LOCK:
                w = _RATE_LAST[0] + self.gap - time.time()
                if tr in LEDGER:
                    w = max(w, _LEDGER_LAST[0] + (1.1 if self.env == "paper" else 0.25) - time.time())
                if w > 0:
                    time.sleep(w)
                _RATE_LAST[0] = time.time()
                if tr in LEDGER:
                    _LEDGER_LAST[0] = _RATE_LAST[0]
            h = {"content-type": "application/json; charset=utf-8", "authorization": f"Bearer {self.token()}",
                 "appkey": self.key, "appsecret": self.secret, "tr_id": self._tr(tr), "custtype": "P", "tr_cont": tr_cont}
            try:
                if method == "GET":
                    r = self.s.get(self.base + path, headers=h, params=params, timeout=(3, 5) if fast else (4, 8))
                else:
                    r = self.s.post(self.base + path, headers=h, data=json.dumps(body), timeout=10)
            except requests.RequestException as e:
                if attempt == 3 or fast or (order and not _not_sent(e)):
                    raise KISError("NET", type(e).__name__, tr) from e
                time.sleep(1 + attempt)
                continue
            try:
                d = r.json()
            except ValueError:
                if not order and attempt < 3:         # 증권사 서버 오류 화면(502 등) → 조회·취소는 다시
                    time.sleep(1 + attempt)
                    continue
                d = {"rt_cd": "9", "msg_cd": "NET" if order else str(r.status_code), "msg1": f"응답 해석 실패(HTTP {r.status_code})"}
            code = str(d.get("msg_cd", ""))
            if code in ("EGW00201", "EGW00215"):      # 초당 거래건수 초과(호출·원장) → 잠시 뒤 다시(알림 없이)
                time.sleep(1.5 + attempt)
                continue
            if code in ("EGW00123", "EGW00121"):      # 토큰 만료·무효 → 새로 받기
                with _TOKEN_LOCK:
                    self._tok, self._exp = "", 0.0
                    if self.token_file and self.token_file.exists():
                        self.token_file.unlink(missing_ok=True)
                continue
            if tr in ("buy", "us_buy") and r.status_code >= 500 and str(d.get("rt_cd")) != "0" and (not code or code.startswith("EGW")):
                # 증권사 중계 서버의 장애(라우팅 오류 등, 위의 호출 한도·토큰은 빼고): 매수가 안쪽까지 들어갔는지 알 수 없음
                # → 응답 끊김(NET)과 똑같이 알려, 부른 쪽이 주문 목록부터 확인하고 다시 내게 함(두 번 사지 않게).
                # 매도는 주문 가능 수량을 넘겨 팔 수 없으니 그대로 두어 손절이 늦어지지 않게 함.
                raise KISError("NET", f"{code or r.status_code} {str(d.get('msg1', '')).strip()}", tr)
            if str(d.get("rt_cd")) != "0":
                raise KISError(code, str(d.get("msg1", "")).strip(), tr)
            return d, dict(r.headers)
        raise KISError("RETRY", "재시도 초과", tr)

    # ───────────── 시세 ─────────────
    def price(self, code: str) -> dict:
        d, _ = self._req("GET", "/uapi/domestic-stock/v1/quotations/inquire-price", "price",
                         params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
        o = d.get("output") or {}
        f = lambda k: float(o.get(k) or 0)  # noqa: E731
        return {"prpr": f("stck_prpr"), "oprc": f("stck_oprc"), "hgpr": f("stck_hgpr"), "lwpr": f("stck_lwpr"),
                "sdpr": f("stck_sdpr"), "vol": f("acml_vol"), "name": o.get("hts_kor_isnm", "")}

    def holidays(self, day: dt.date) -> dict:
        """{'YYYY-MM-DD': 개장일 여부} — 기준일부터 약 한 달. 하루 한 번만 부르기(증권사 권장)."""
        d, _ = self._req("GET", "/uapi/domestic-stock/v1/quotations/chk-holiday", "holiday",
                         params={"BASS_DT": day.strftime("%Y%m%d"), "CTX_AREA_NK": "", "CTX_AREA_FK": ""})
        out = {}
        for r in d.get("output") or []:
            b = str(r.get("bass_dt", ""))
            if len(b) == 8:
                out[f"{b[:4]}-{b[4:6]}-{b[6:]}"] = r.get("opnd_yn") == "Y"
        return out

    # ───────────── 계좌 ─────────────
    def balance(self) -> dict:
        hold, tot = {}, {}
        fk, nk, cont = "", "", ""
        for _ in range(10):
            d, hd = self._req("GET", "/uapi/domestic-stock/v1/trading/inquire-balance", "balance", params={
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02", "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00", "CTX_AREA_FK100": fk, "CTX_AREA_NK100": nk},
                tr_cont=cont)
            for r in d.get("output1") or []:
                q = int(float(r.get("hldg_qty") or 0))
                if q <= 0:
                    continue
                hold[r["pdno"]] = {"qty": q, "sellable": int(float(r.get("ord_psbl_qty") or 0)), "avg": float(r.get("pchs_avg_pric") or 0),
                                   "price": float(r.get("prpr") or 0), "value": float(r.get("evlu_amt") or 0), "name": r.get("prdt_name", "")}
            o2 = d.get("output2") or [{}]
            tot = o2[0] if isinstance(o2, list) and o2 else (o2 or {})
            if hd.get("tr_cont") in ("F", "M"):
                fk, nk, cont = d.get("ctx_area_fk100", ""), d.get("ctx_area_nk100", ""), "N"
                continue
            break
        f = lambda k: float(tot.get(k) or 0)  # noqa: E731
        stocks = sum(h["value"] for h in hold.values())
        return {"holdings": hold, "cash": f("dnca_tot_amt"), "cash_d2": f("prvs_rcdl_excc_amt"), "stocks": stocks,
                "total": f("tot_evlu_amt") or (stocks + f("prvs_rcdl_excc_amt"))}

    def buyable(self, code: str = "153130", price: float = 0) -> float:
        """미수 없이 살 수 있는 금액(매도 체결 대금 포함). 종목코드가 필요해 기본은 단기채 ETF로 조회."""
        d, _ = self._req("GET", "/uapi/domestic-stock/v1/trading/inquire-psbl-order", "psbl", params={
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "PDNO": code, "ORD_UNPR": str(int(price)) if price else "",
            "ORD_DVSN": "00" if price else "01", "CMA_EVLU_AMT_ICLD_YN": "N", "OVRS_ICLD_YN": "N"})
        o = d.get("output") or {}
        return float(o.get("nrcvb_buy_amt") or o.get("ord_psbl_cash") or 0)

    # ───────────── 주문 ─────────────
    def order(self, code: str, side: str, qty: int, price: float = 0, market: bool = False) -> dict:
        if qty <= 0:
            raise ValueError("수량 0")
        body = {"CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "PDNO": code, "ORD_DVSN": "01" if market else "00",
                "ORD_QTY": str(int(qty)), "ORD_UNPR": "0" if market else str(int(price)), "EXCG_ID_DVSN_CD": "KRX",
                "SLL_TYPE": "01" if side == "sell" else "", "CNDT_PRIC": ""}
        d, _ = self._req("POST", "/uapi/domestic-stock/v1/trading/order-cash", side, body=body)
        o = d.get("output") or {}
        return {"odno": o.get("ODNO", ""), "orgno": o.get("KRX_FWDG_ORD_ORGNO", ""), "time": o.get("ORD_TMD", "")}

    def cancel(self, odno: str, orgno: str) -> dict:
        body = {"CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "KRX_FWDG_ORD_ORGNO": orgno, "ORGN_ODNO": odno, "ORD_DVSN": "00",
                "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": "0", "ORD_UNPR": "0", "QTY_ALL_ORD_YN": "Y", "EXCG_ID_DVSN_CD": "KRX"}
        d, _ = self._req("POST", "/uapi/domestic-stock/v1/trading/order-rvsecncl", "cancel", body=body)
        return d.get("output") or {}

    def fills(self, day: dt.date | None = None) -> list[dict]:
        """그날 주문·체결 목록: [{odno, orgno, code, side, qty, filled, avg, left, cancelled}]."""
        ds = (day or dt.date.today()).strftime("%Y%m%d")
        out, fk, nk, cont = [], "", "", ""
        for _ in range(20):
            d, hd = self._req("GET", "/uapi/domestic-stock/v1/trading/inquire-daily-ccld", "fills", params={
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "INQR_STRT_DT": ds, "INQR_END_DT": ds, "SLL_BUY_DVSN_CD": "00",
                "INQR_DVSN": "00", "PDNO": "", "CCLD_DVSN": "00", "ORD_GNO_BRNO": "", "ODNO": "", "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "", "CTX_AREA_FK100": fk, "CTX_AREA_NK100": nk, "EXCG_ID_DVSN_CD": "KRX"}, tr_cont=cont)
            for r in d.get("output1") or []:
                out.append({"odno": r.get("odno", ""), "orgno": r.get("ord_gno_brno", ""), "code": r.get("pdno", ""),
                            "side": "sell" if r.get("sll_buy_dvsn_cd") == "01" else "buy", "qty": int(float(r.get("ord_qty") or 0)),
                            "filled": int(float(r.get("tot_ccld_qty") or 0)), "avg": float(r.get("avg_prvs") or 0),
                            "left": int(float(r.get("rmn_qty") or 0)), "cancelled": r.get("cncl_yn") == "Y",
                            "orig": str(r.get("orgn_odno") or "").strip("0")})      # 정정·취소 주문이면 원주문 번호
            if hd.get("tr_cont") in ("F", "M"):
                fk, nk, cont = d.get("ctx_area_fk100", ""), d.get("ctx_area_nk100", ""), "N"
                continue
            break
        return out

    # ───────────── 미국 주식(MSTR) ─────────────
    def us_price(self, sym: str, excd: str = "NAS") -> dict:
        d, _ = self._req("GET", "/uapi/overseas-price/v1/quotations/price", "us_price", params={"AUTH": "", "EXCD": excd, "SYMB": sym})
        o = d.get("output") or {}
        f = lambda k: float(o.get(k) or 0)  # noqa: E731
        return {"last": f("last"), "base": f("base"), "ok": str(o.get("ordy", "")).strip()}

    def us_balance(self) -> dict:
        """미국 보유(달러)·외화 예수금·환율. holdings: {종목: {qty, sellable, avg, price, value_usd}}."""
        d, _ = self._req("GET", "/uapi/overseas-stock/v1/trading/inquire-present-balance", "us_bal", params={
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "WCRC_FRCR_DVSN_CD": "02", "NATN_CD": "840", "TR_MKET_CD": "00", "INQR_DVSN_CD": "00"})
        f = lambda r, k: float((r or {}).get(k) or 0)  # noqa: E731
        hold, rate = {}, 0.0
        for r in d.get("output1") or []:
            q = int(f(r, "cblc_qty13"))
            if q <= 0:
                continue
            hold[str(r.get("pdno", "")).strip()] = {"qty": q, "sellable": int(f(r, "ord_psbl_qty1")), "avg": f(r, "avg_unpr3"),
                                                    "price": f(r, "ovrs_now_pric1"), "value_usd": f(r, "frcr_evlu_amt2")}
            rate = rate or f(r, "bass_exrt")
        usd = 0.0
        o2 = d.get("output2") or []
        for r in (o2 if isinstance(o2, list) else [o2]):
            if str(r.get("crcy_cd", "USD")).upper() in ("USD", ""):
                usd += f(r, "frcr_dncl_amt_2")
                rate = rate or f(r, "frst_bltn_exrt")
        return {"holdings": hold, "usd_cash": usd, "rate": rate}

    def us_buyable(self, sym: str, price: float) -> int:
        """이 가격에 살 수 있는 최대 수량(통합증거금이면 원화 예수금까지 포함)."""
        d, _ = self._req("GET", "/uapi/overseas-stock/v1/trading/inquire-psamount", "us_psbl", params={
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "OVRS_EXCG_CD": "NASD", "OVRS_ORD_UNPR": f"{price:.2f}", "ITEM_CD": sym})
        o = d.get("output") or {}
        return int(max(float(o.get(k) or 0) for k in ("ovrs_max_ord_psbl_qty", "max_ord_psbl_qty", "echm_af_ord_psbl_qty", "ord_psbl_qty")))

    def us_order(self, sym: str, side: str, qty: int, price: float) -> dict:
        """지정가 주문(나스닥 상장). 가격은 센트 단위."""
        if qty <= 0:
            raise ValueError("수량 0")
        body = {"CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "OVRS_EXCG_CD": "NASD", "PDNO": sym, "ORD_QTY": str(int(qty)),
                "OVRS_ORD_UNPR": f"{price:.2f}", "CTAC_TLNO": "", "MGCO_APTM_ODNO": "", "SLL_TYPE": "00" if side == "sell" else "",
                "ORD_SVR_DVSN_CD": "0", "ORD_DVSN": "00"}
        d, _ = self._req("POST", "/uapi/overseas-stock/v1/trading/order", "us_" + side, body=body)
        o = d.get("output") or {}
        return {"odno": o.get("ODNO", ""), "orgno": o.get("KRX_FWDG_ORD_ORGNO", ""), "time": o.get("ORD_TMD", "")}

    def us_cancel(self, sym: str, odno: str, qty: int) -> dict:
        body = {"CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "OVRS_EXCG_CD": "NASD", "PDNO": sym, "ORGN_ODNO": odno,
                "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": str(int(qty)), "OVRS_ORD_UNPR": "0", "MGCO_APTM_ODNO": "", "ORD_SVR_DVSN_CD": "0"}
        d, _ = self._req("POST", "/uapi/overseas-stock/v1/trading/order-rvsecncl", "us_cancel", body=body)
        return d.get("output") or {}

    def us_fills(self, day: dt.date) -> list[dict]:
        """그날(미국 현지 날짜) 미국 주문 목록: [{odno, code, side, qty, filled, avg, left, status}]."""
        ds = day.strftime("%Y%m%d")
        paper = self.env == "paper"
        out, fk, nk, cont = [], "", "", ""
        for _ in range(10):
            d, hd = self._req("GET", "/uapi/overseas-stock/v1/trading/inquire-ccnl", "us_fills", params={
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "PDNO": "" if paper else "%", "ORD_STRT_DT": ds, "ORD_END_DT": ds,
                "SLL_BUY_DVSN": "00", "CCLD_NCCS_DVSN": "00", "OVRS_EXCG_CD": "" if paper else "%", "SORT_SQN": "" if paper else "DS",
                "ORD_DT": "", "ORD_GNO_BRNO": "", "ODNO": "", "CTX_AREA_NK200": nk, "CTX_AREA_FK200": fk}, tr_cont=cont)
            for r in d.get("output") or []:
                q = lambda k: int(float(r.get(k) or 0))  # noqa: E731
                out.append({"odno": r.get("odno", ""), "code": str(r.get("pdno", "")).strip(), "side": "sell" if r.get("sll_buy_dvsn_cd") == "01" else "buy",
                            "qty": q("ft_ord_qty"), "filled": q("ft_ccld_qty"), "avg": float(r.get("ft_ccld_unpr3") or 0), "left": q("nccs_qty"),
                            "status": r.get("prcs_stat_name", ""), "reject": r.get("rjct_rson_name") or r.get("rjct_rson") or ""})
            if hd.get("tr_cont") in ("F", "M"):
                fk, nk, cont = d.get("ctx_area_fk200", ""), d.get("ctx_area_nk200", ""), "N"
                continue
            break
        return out


def tick(p: float) -> int:
    """한국거래소 호가 단위(2023년 이후 주식). ETF는 가격과 상관없이 5원(2,000원 미만 1원)."""
    for lim, t in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return t
    return 1000


def tick_etf(p: float) -> int:
    return 1 if p < 2000 else 5


def floor_tick(p: float, etf: bool = False) -> int:
    t = tick_etf(p) if etf else tick(p)
    return int(p // t * t)


def ceil_tick(p: float, etf: bool = False) -> int:
    t = tick_etf(p) if etf else tick(p)
    return int(-(-p // t) * t)
