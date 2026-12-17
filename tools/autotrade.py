# -*- coding: utf-8 -*-
"""B 균형형 자동매매 실행기 — 클라우드 서버에서 상주(systemd)하며 한국투자증권·업비트에 주문을 냅니다.

하루 흐름(한국 시간, 거래일):
  16:20~21:00  주문 계획 만들기(tools/live.py) → 텔레그램으로 '내일 자동 주문 예정' 요약
  07:10~08:25  계획이 없으면 한 번 더 시도(없으면 그날 신규 매수 쉼, 손절은 계속)
  08:35        장전: 규칙 매도(시가 시장가) · 장부에 없는 자동매매 종목 정리 · 매수 자금 마련(쉬는 돈 ETF 매도)
  09:00:30     시가 확인 뒤 매수(시가 ≤ 지정가, 시가 > 손절가일 때만 지정가 주문, 빠지면 예비 종목)
  09:06        미체결 매수 취소 · 체결분을 자동매매 보유 목록에 기록
  09:10        남은 현금을 한국 몫 쉬는 돈 ETF(금 또는 단기채)로
  09:15        (매월 첫 거래일·처음 시작한 날) ETF 리밸런싱: S&P500 24 · 금 14 · 국채10년 5 · 한국 몫 48(주식+쉬는 돈)
  09:01~15:19  손절 감시(20초마다 현재가 ≤ 손절가면 시장가 매도)
  15:40        잔고 대조·하루 보고
매일 09:03   비트코인(업비트): 전날 일봉 종가가 200일선 위면 보유, 아래면 원화

안전장치: 모의투자 기본(KIS_ENV=paper) · 실전은 ALLOW_REAL=yes 필요 · 텔레그램 /멈춤(신규 매수·리밸런싱 중지, 손절·규칙 매도는 계속)
· 같은 작업은 하루 한 번 · 주문 하나 한도 · 연속 오류 5번이면 자동 멈춤 · 사람이 산 종목은 건드리지 않음(자동매매가 산 종목만 관리)

사용:
  python tools/autotrade.py check            # 연결 점검(주문 없음): 토큰·잔고·현재가·업비트·텔레그램
  python tools/autotrade.py plan             # 주문 계획 만들기(주문 없음)
  python tools/autotrade.py job 이름 [--dry]  # 작업 하나만(preopen, buys, cancel, sweep, rebalance, monitor, close, btc)
  python tools/autotrade.py run              # 상주 실행(서버)
설정: $AUTOTRADE_HOME/.env (기본 ~/autotrade/.env) — 키·계좌번호는 여기에만. 이 저장소(공개)에는 절대 넣지 않음.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from kis import KIS, KISError, ceil_tick, floor_tick, tick_etf  # noqa: E402
from upbit import Upbit, UpbitError  # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
W = {"KR": 0.48, "SPX": 0.24, "GOLD": 0.14, "KTB": 0.05, "BTC": 0.09}          # tools/live.py와 같아야 함(계획 파일 값을 우선)
ETF = {"SPX": "360750", "GOLD": "411060", "KTB": "148070", "BOND": "153130"}
ETF_NAME = {"360750": "S&P500 ETF", "411060": "금현물 ETF", "148070": "국고채10년 ETF", "153130": "단기채 ETF"}
MAX_STOCK_PCT = 0.12          # 종목 하나 매수 한도: 전체의 12%(모델 최대 약 9.6%)
MAX_ETF_PCT = 0.70            # ETF 주문 하나 한도: 전체의 70%(처음 시작한 날 금 14% + 한국 몫 쉬는 돈 약 48%를 한 번에 사는 경우)
MAX_ORDERS_DAY = 40
HOME = Path(os.environ.get("AUTOTRADE_HOME", str(Path.home() / "autotrade")))


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


# ─────────────────────────────── 설정·기록 ───────────────────────────────
def load_env() -> None:
    f = HOME / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.split(" #")[0].split("\t#")[0].strip().strip('"').strip("'")     # 줄 끝 설명(# ...)은 값이 아님
                os.environ.setdefault(k.strip(), v)


class Store:
    def __init__(self, home: Path):
        self.d = home / "data"
        for sub in ("plans", "journal", "logs", "cache", "live_state"):
            (self.d / sub).mkdir(parents=True, exist_ok=True)
        self.sf = self.d / "state.json"
        self.st = json.loads(self.sf.read_text()) if self.sf.exists() else {}
        for k, v in (("halt", False), ("halt_reason", ""), ("tg_offset", 0), ("done", {}), ("owned", {}), ("eq_hist", {}),
                     ("err", 0), ("plan_try", {}), ("init_done", False), ("btc_on", None), ("alerts", {})):
            self.st.setdefault(k, v)

    def save(self) -> None:
        tmp = self.sf.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, ensure_ascii=False, indent=1))
        tmp.replace(self.sf)

    def log(self, msg: str) -> None:
        line = f"{now_kst():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        with open(self.d / "logs" / f"{now_kst():%Y-%m}.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def journal(self, rec: dict) -> None:
        rec = dict(rec, t=now_kst().isoformat(timespec="seconds"))
        with open(self.d / "journal" / f"{now_kst():%Y-%m-%d}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def today_journal(self, day: dt.date | None = None) -> list[dict]:
        f = self.d / "journal" / f"{(day or now_kst().date()):%Y-%m-%d}.jsonl"
        if not f.exists():
            return []
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]

    def done(self, job: str, day: dt.date | None = None) -> bool:
        return job in self.st["done"].get(str(day or now_kst().date()), [])

    def mark(self, job: str) -> None:
        d = str(now_kst().date())
        self.st["done"].setdefault(d, []).append(job)
        for k in sorted(self.st["done"])[:-10]:
            del self.st["done"][k]
        self.save()


# ─────────────────────────────── 달력 ───────────────────────────────
def kr_holidays(years) -> set:
    out = set()
    try:
        import holidays  # type: ignore
        for y in years:
            out |= set(holidays.KR(years=y).keys())
    except Exception:  # noqa: BLE001
        pass
    for y in years:
        out.add(dt.date(y, 12, 31))
        out.add(dt.date(y, 5, 1))
    return out


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in kr_holidays({d.year})


def next_trading_day(d: dt.date) -> dt.date:
    x = d + dt.timedelta(days=1)
    while not is_trading_day(x):
        x += dt.timedelta(days=1)
    return x


def prev_trading_day(d: dt.date) -> dt.date:
    x = d - dt.timedelta(days=1)
    while not is_trading_day(x):
        x -= dt.timedelta(days=1)
    return x


def first_trading_day_of_month(d: dt.date) -> bool:
    return is_trading_day(d) and prev_trading_day(d).month != d.month


# ─────────────────────────────── 실행기 ───────────────────────────────
class Trader:
    def __init__(self, dry: bool = False):
        load_env()
        self.S = Store(HOME)
        self.env = os.environ.get("KIS_ENV", "paper")
        if self.env == "real" and os.environ.get("ALLOW_REAL", "").lower() != "yes":
            raise SystemExit("실전(KIS_ENV=real)은 .env에 ALLOW_REAL=yes가 있어야 합니다.")
        self.dry = dry
        self.kis = KIS.from_env(self.S.d / "kis_token.json")
        ak, sk = os.environ.get("UPBIT_ACCESS_KEY", ""), os.environ.get("UPBIT_SECRET_KEY", "")
        self.up = Upbit(ak, sk) if ak and sk else None
        self.limit = float(os.environ.get("CAPITAL_LIMIT", "0") or 0)
        self.n_orders = 0
        self._plan_cache: tuple[str, dict] | None = None

    # ───── 알림 ─────
    def tell(self, text: str) -> None:
        self.S.log("텔레그램: " + text.replace("\n", " / ")[:300])
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        if not tok or not chat:
            return
        tag = "🧪모의 " if self.env == "paper" else ""
        for i in range(0, len(text), 3800):
            try:
                requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", data={"chat_id": chat, "text": (tag if i == 0 else "") + text[i:i + 3800]},
                              timeout=20)
            except requests.RequestException as e:
                self.S.log(f"텔레그램 실패 {type(e).__name__}")

    def alert_once(self, key: str, text: str) -> None:
        d = str(now_kst().date())
        if self.S.st["alerts"].get(key) == d:
            return
        self.S.st["alerts"][key] = d
        self.S.save()
        self.tell(text)

    # ───── 계획 ─────
    def plan_path(self, day: dt.date) -> Path:
        return self.S.d / "plans" / f"{day}.json"

    def plan(self, day: dt.date) -> dict | None:
        p = self.plan_path(day)
        if not p.exists():
            return None
        if self._plan_cache and self._plan_cache[0] == str(day):
            return self._plan_cache[1]
        d = json.loads(p.read_text(encoding="utf-8"))
        self._plan_cache = (str(day), d)
        return d

    def weights(self, plan: dict | None) -> dict:
        w = dict(W)
        if plan and plan.get("weights"):
            w.update(plan["weights"])
        return w

    def make_plan(self) -> bool:
        """tools/live.py로 다음 거래일 계획을 만듦(시세가 아직이면 아무것도 안 만들고 False)."""
        tmp = self.S.d / "plans" / "_new.json"
        tmp.unlink(missing_ok=True)
        cmd = [sys.executable, str(ROOT / "tools" / "live.py"), "--dry", "--out", str(tmp), "--cache", str(self.S.d / "cache"),
               "--state", str(self.S.d / "live_state")]
        if os.environ.get("LIVE_START"):
            cmd += ["--start", os.environ["LIVE_START"]]
        self.S.log("계획 만들기 시작")
        with open(self.S.d / "logs" / f"plan_{now_kst():%Y-%m-%d}.log", "a", encoding="utf-8") as fh:
            r = subprocess.run(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT, timeout=3600, env=dict(os.environ))
        if r.returncode != 0 or not tmp.exists():
            self.S.log(f"계획 없음(종료 코드 {r.returncode}) — 시세가 아직이거나 오류, 로그 data/logs/plan_*.log")
            return False
        d = json.loads(tmp.read_text(encoding="utf-8"))
        nd = d.get("next")
        tmp.replace(self.plan_path(dt.date.fromisoformat(nd)))
        self._plan_cache = None
        self.tell(self.plan_summary(d))
        return True

    def plan_summary(self, d: dict) -> str:
        nm = d.get("names", {})
        w = self.weights(d)
        L = [f"🗓 {d['next']} 자동 주문 예정 ({d['asof']} 종가 기준)"]
        for o in d["orders"]:
            L.append(f"  매수 {nm.get(o['sym'], o['sym'])}: 지정가 {floor_tick(o['limit']):,} · 손절 {floor_tick(o['stop']):,} · 전체의 {o['w'] * w['KR']:.1f}%")
        if d.get("backups"):
            L.append(f"  예비 {len(d['backups'])}개(위 매수가 시가 조건으로 빠질 때만)")
        for p in d["positions"]:
            if p["exit"]:
                L.append(f"  매도 {nm.get(p['sym'], p['sym'])}: {p['exit']} (시가)")
        if not d["orders"] and not any(p["exit"] for p in d["positions"]):
            L.append("  한국 주식 매매 없음")
        L.append(f"  쉬는 돈: {'금 ETF' if d.get('kr_idle') == 'GOLD' else '단기채 ETF'} · 새 진입 크기 ×{d['ddm']:g}"
                 f"{' · 내일 월초 리밸런싱' if d.get('rebalance') else ''}")
        if d.get("btc"):
            L.append(f"  비트코인 200일선 {'위' if d['btc']['on'] else '아래'}({d['btc']['gap'] * 100:+.1f}%)")
        if self.S.st["halt"]:
            L.append(f"  ⏸ 멈춤 상태: 신규 매수·리밸런싱 안 함 ({self.S.st['halt_reason']}) — /재개 로 풀기")
        return "\n".join(L)

    # ───── 금액 ─────
    def account(self) -> dict:
        b = self.kis.balance()
        up_total, btc_val, krw_up, btc_qty = 0.0, 0.0, 0.0, 0.0
        if self.up and self.env == "real":
            bal = self.up.balances()
            krw_up = bal.get("KRW", (0, 0))[0]
            btc_qty = bal.get("BTC", (0, 0))[0]
            btc_val = btc_qty * self.up.price() if btc_qty > 0 else 0.0
            up_total = krw_up + btc_val
        b.update(up_total=up_total, btc_val=btc_val, krw_up=krw_up, btc_qty=btc_qty)
        return b

    def bases(self, acct: dict, w: dict) -> dict:
        """kis = 증권 계좌에서 굴릴 금액, total = 전체(증권+업비트). 모의·업비트 없음이면 증권 계좌가 비트코인 뺀 91%라고 봄."""
        kis_total = acct["total"]
        if self.limit > 0:
            kis_total = min(kis_total, self.limit * (1 - w["BTC"]))
        total = kis_total + acct["up_total"] if acct["up_total"] > 0 else kis_total / (1 - w["BTC"])
        kr = kis_total * w["KR"] / (1 - w["BTC"])
        return {"kis": kis_total, "total": total, "kr": kr}

    # ───── 주문(기록·한도·중복 방지) ─────
    def send(self, job: str, code: str, side: str, qty: int, price: float = 0, market: bool = False, why: str = "",
             cap_value: float | None = None) -> dict | None:
        key = f"{job}|{code}|{side}|{why}"
        if any(r.get("key") == key and r.get("ok") for r in self.S.today_journal()):
            self.S.log(f"중복 주문 막음: {key}")
            return None
        if self.n_orders >= MAX_ORDERS_DAY:
            self.alert_once("maxorders", "⚠ 하루 주문 수 한도에 닿아 오늘 남은 주문을 내지 않습니다.")
            return None
        est = qty * (price or self.kis.price(code)["prpr"])
        if side == "buy" and cap_value is not None and est > cap_value * 1.001:
            self.alert_once(f"cap{code}", f"⚠ {code} 매수 금액 {est:,.0f}원이 한도 {cap_value:,.0f}원을 넘어 주문하지 않았습니다.")
            return None
        rec = {"key": key, "job": job, "code": code, "side": side, "qty": int(qty), "price": price, "market": market, "why": why}
        if self.dry:
            self.S.log(f"[시험] 주문 안 냄: {rec}")
            return {"odno": "DRY", "orgno": ""}
        try:
            r = self.kis.order(code, side, int(qty), price, market)
            self.n_orders += 1
            self.S.journal(dict(rec, ok=True, odno=r["odno"], orgno=r["orgno"]))
            self.S.log(f"주문 {side} {code} {qty}주 {'시장가' if market else f'{price:,.0f}'} ({why}) → {r['odno']}")
            return r
        except KISError as e:
            self.S.journal(dict(rec, ok=False, err=str(e)))
            self.S.log(f"주문 실패 {side} {code}: {e}")
            self.tell(f"⚠ 주문 실패: {'매수' if side == 'buy' else '매도'} {code} {qty}주 — {e.msg or e.code}")
            return None

    def reduce_owned(self, code: str, q: int) -> None:
        o = self.S.st["owned"].get(code)
        if o is not None and not self.dry:
            o["qty"] -= q
            if o["qty"] <= 0:
                del self.S.st["owned"][code]
            self.S.save()

    def name(self, plan: dict | None, code: str) -> str:
        if code in ETF_NAME:
            return ETF_NAME[code]
        if plan:
            for s, n in (plan.get("names") or {}).items():
                if s.split(".")[0] == code:
                    return n
        return self.S.st["owned"].get(code, {}).get("name", code)

    # ─────────────────────────────── 작업 ───────────────────────────────
    def job_preopen(self) -> None:
        today = now_kst().date()
        plan = self.plan(today)
        if plan is None:
            self.alert_once("noplan", "⚠ 오늘 주문 계획이 없습니다 → 신규 매수는 쉬고, 보유 종목 손절 감시만 합니다.")
            return
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        H = acct["holdings"]
        owned = self.S.st["owned"]
        pos = {p["sym"].split(".")[0]: p for p in plan["positions"]}
        for code, p in pos.items():                       # 손절가는 매일 모델 장부 값으로 갱신
            if code in owned and not p["exit"]:
                owned[code]["stop"] = float(floor_tick(p["stop"]))
        self.S.save()
        proceeds = 0.0
        for code in list(owned):
            h = H.get(code)
            if not h:
                continue
            p = pos.get(code)
            why = None
            if p is None:
                why = "모델 장부에 없음"
            elif p["exit"]:
                why = p["exit"]
            if why:
                q = min(owned[code]["qty"], h["sellable"])
                if q > 0 and self.send("preopen", code, "sell", q, market=True, why=why):
                    proceeds += q * h["price"]
                    self.tell(f"📤 시가 매도 주문: {self.name(plan, code)} {q}주 ({why})")
                    self.reduce_owned(code, q)
        if self.S.st["halt"] or not plan["orders"]:
            return
        need = sum(B["kr"] * o["w"] / 100 for o in plan["orders"])
        cash = self.kis.buyable()
        short = need * 1.01 - cash - proceeds * 0.995
        if short <= 0:
            return
        idle = ETF[plan.get("kr_idle", "BOND")]
        h = H.get(idle)
        if not h:
            self.S.log(f"매수 자금 부족 {short:,.0f}원, 쉬는 돈 ETF 보유 없음 → 매수 크기를 현금에 맞춤")
            return
        room = h["value"] - (B["kis"] * w["GOLD"] / (1 - w["BTC"]) if idle == ETF["GOLD"] else 0.0)
        sell_val = min(short, max(room, 0.0))
        q = min(h["sellable"], math.ceil(sell_val / h["price"])) if h["price"] > 0 else 0
        if q > 0:
            self.send("preopen", idle, "sell", q, market=True, why="매수 자금")

    def job_buys(self) -> None:
        today = now_kst().date()
        plan = self.plan(today)
        if plan is None or self.S.st["halt"] or not plan["orders"]:
            return
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        for _ in range(12):                                # 시가가 잡힐 때까지(최대 약 1분)
            if self.kis.price(plan["orders"][0]["sym"].split(".")[0])["oprc"] > 0:
                break
            time.sleep(5)
        backups = list(plan.get("backups") or [])
        queue = list(plan["orders"])
        bought = []
        while queue:
            o = queue.pop(0)
            code = o["sym"].split(".")[0]
            if code in acct["holdings"] or code in self.S.st["owned"]:
                continue
            px = self.kis.price(code)
            lim, stp = floor_tick(o["limit"]), floor_tick(o["stop"])
            op = px["oprc"]
            skip = None
            if op <= 0:
                skip = "시가 없음(거래 정지?)"
            elif op > lim:
                skip = f"시가 {op:,.0f} > 지정가 {lim:,}"
            elif op <= stp:
                skip = f"시가 {op:,.0f} ≤ 손절가 {stp:,}"
            if skip:
                self.tell(f"↪ 매수 건너뜀: {self.name(plan, code)} — {skip}")
                if backups:                                # 모델과 같음: 시가 조건으로 빠진 수만큼 예비 종목을 순서대로
                    queue.append(backups.pop(0))
                continue
            val = B["kr"] * o["w"] / 100
            cash = self.kis.buyable(code, lim)
            qty = int(min(val, cash * 0.995) // lim)
            if qty < 1:
                self.tell(f"↪ 매수 못 함: {self.name(plan, code)} — 살 돈 부족(필요 {val:,.0f}원, 가능 {cash:,.0f}원)")
                continue
            r = self.send("buys", code, "buy", qty, lim, why=f"돌파 {o['g']}", cap_value=B["total"] * MAX_STOCK_PCT)
            if r:
                bought.append(f"{self.name(plan, code)} {qty}주 @{lim:,}(손절 {stp:,})")
                self.S.st.setdefault("pending", {})[code] = {"stop": stp, "name": self.name(plan, code), "odno": r["odno"], "orgno": r["orgno"]}
                self.S.save()
        if bought:
            self.tell("📥 매수 주문(지정가, 09:06 미체결 취소):\n  " + "\n  ".join(bought))

    def job_cancel(self) -> None:
        """미체결 매수 취소 → 체결분을 자동매매 보유 목록(owned)에 기록."""
        today = now_kst().date()
        fills = {f["odno"]: f for f in self.kis.fills(today)}
        pend = self.S.st.get("pending", {})
        for r in self.S.today_journal():
            if not r.get("ok") or r["side"] != "buy" or r["job"] != "buys":
                continue
            f = fills.get(r["odno"])
            if f and f["left"] > 0 and not f["cancelled"] and not self.dry:
                try:
                    self.kis.cancel(r["odno"], r.get("orgno") or f.get("orgno", ""))
                    self.S.log(f"미체결 취소 {r['code']} {f['left']}주")
                except KISError as e:
                    self.S.log(f"취소 실패 {r['code']}: {e}")
        time.sleep(2)
        fills = {f["odno"]: f for f in self.kis.fills(today)}
        msg = []
        for code, pdx in list(pend.items()):
            f = fills.get(pdx["odno"])
            q = f["filled"] if f else 0
            if q > 0:
                o = self.S.st["owned"].setdefault(code, {"qty": 0, "stop": pdx["stop"], "since": str(today), "name": pdx["name"]})
                o["qty"] += q
                o["stop"] = pdx["stop"]
                msg.append(f"{pdx['name']} {q}주 @{f['avg']:,.0f}")
            del pend[code]
        self.S.save()
        if msg:
            self.tell("✅ 매수 체결: " + ", ".join(msg))

    def job_sweep(self) -> None:
        """남은 현금 → 한국 몫 쉬는 돈 ETF(월초 리밸런싱 날은 리밸런싱이 맡음)."""
        today = now_kst().date()
        plan = self.plan(today)
        if self.S.st["halt"] or plan is None or self.rebalance_day(today):
            return
        w = self.weights(plan)
        B = self.bases(self.account(), w)
        cash = self.kis.buyable()
        excess = cash - max(100_000, B["kis"] * 0.003)
        if excess < max(300_000, B["kis"] * 0.005):
            return
        idle = ETF[plan.get("kr_idle", "BOND")]
        px = self.kis.price(idle)["prpr"]
        lim = ceil_tick(px + tick_etf(px), etf=True)
        q = int(excess // lim)
        if q > 0:
            self.send("sweep", idle, "buy", q, lim, why="남은 현금", cap_value=B["total"] * MAX_ETF_PCT)

    def rebalance_day(self, d: dt.date) -> bool:
        return first_trading_day_of_month(d) or not self.S.st["init_done"]

    def job_rebalance(self) -> None:
        today = now_kst().date()
        if not self.rebalance_day(today) or self.S.st["halt"]:
            return
        plan = self.plan(today)
        w = self.weights(plan)
        idle_key = (plan or {}).get("kr_idle", "BOND")
        acct = self.account()
        B = self.bases(acct, w)
        H = acct["holdings"]
        stock_val = sum(H[c]["value"] for c in self.S.st["owned"] if c in H)
        k = B["kis"] / (1 - w["BTC"])
        tgt = {ETF["SPX"]: k * w["SPX"], ETF["GOLD"]: k * w["GOLD"], ETF["KTB"]: k * w["KTB"], ETF["BOND"]: 0.0}
        tgt[ETF[idle_key]] += max(B["kr"] - stock_val, 0.0) * 0.99
        band = max(B["kis"] * 0.005, 100_000)
        plan_txt = []
        for rnd in range(4):                                   # 매도 → 매수, 미체결은 1분 뒤 새 가격으로 다시(마지막은 시장가)
            acct = self.account()
            H = acct["holdings"]
            diffs = {c: t - (H[c]["value"] if c in H else 0.0) for c, t in tgt.items()}
            todo = {c: v for c, v in diffs.items() if abs(v) >= band}
            if not todo:
                break
            last = rnd == 3
            for c, v in sorted(todo.items(), key=lambda x: x[1]):     # 매도 먼저
                if v >= 0:
                    continue
                px = self.kis.price(c)["prpr"]
                q = min(int(-v // px), H.get(c, {}).get("sellable", 0))
                if q > 0 and self.send("rebalance", c, "sell", q, floor_tick(px - tick_etf(px), etf=True), market=last, why=f"리밸런싱{rnd}"):
                    plan_txt.append(f"{ETF_NAME[c]} −{q * px / 1e4:,.0f}만")
            time.sleep(15)
            for c, v in sorted(todo.items(), key=lambda x: -x[1]):
                if v <= 0:
                    continue
                px = self.kis.price(c)["prpr"]
                lim = ceil_tick(px + tick_etf(px), etf=True)
                cash = self.kis.buyable(c, lim)
                q = int(min(v, cash * 0.995) // lim)
                if q > 0 and self.send("rebalance", c, "buy", q, lim, market=last, why=f"리밸런싱{rnd}", cap_value=B["total"] * MAX_ETF_PCT):
                    plan_txt.append(f"{ETF_NAME[c]} +{q * lim / 1e4:,.0f}만")
            time.sleep(60)
            for f in self.kis.fills(today):                    # 남은 리밸런싱 주문 취소 → 다음 회차에 새 가격으로
                if f["left"] > 0 and not f["cancelled"] and f["code"] in tgt and not self.dry:
                    try:
                        self.kis.cancel(f["odno"], f["orgno"])
                    except KISError as e:
                        self.S.log(f"리밸런싱 취소 실패 {f['code']}: {e}")
        self.S.st["init_done"] = True
        self.S.save()
        self.tell("⚖ 리밸런싱: " + (" · ".join(plan_txt) if plan_txt else "차이가 작아 매매 없음"))
        self.check_btc_drift(acct, B, w)

    def check_btc_drift(self, acct: dict, B: dict, w: dict) -> None:
        if not (self.up and self.env == "real"):
            return
        share = acct["up_total"] / B["total"] if B["total"] > 0 else 0.0
        band = float(os.environ.get("BTC_BAND", "0.03"))
        if abs(share - w["BTC"]) > band:
            amt = (w["BTC"] - share) * B["total"]
            way = "증권 계좌 → 업비트" if amt > 0 else "업비트 → 증권 계좌"
            self.tell(f"🔁 이체 필요: 업비트 몫 {share * 100:.1f}% (목표 {w['BTC'] * 100:.0f}%). {way}로 약 {abs(amt) / 1e4:,.0f}만원 옮겨 주세요."
                      " (거래소 간 이체는 API가 없어 직접 해야 합니다)")

    def monitor_once(self) -> None:
        owned = self.S.st["owned"]
        if not owned:
            return
        stopped = self.S.st.setdefault("stopped", {})
        d = str(now_kst().date())
        for code, o in list(owned.items()):
            if o.get("stop", 0) <= 0 or stopped.get(code) == d or o.get("since") == d and now_kst().time() < dt.time(9, 6):
                continue
            px = self.kis.price(code)["prpr"]
            if 0 < px <= o["stop"]:
                b = self.kis.balance()["holdings"].get(code)
                q = min(o["qty"], b["sellable"]) if b else 0
                stopped[code] = d
                self.S.save()
                if q > 0 and self.send("monitor", code, "sell", q, market=True, why="손절"):
                    self.tell(f"🛑 손절 매도: {o.get('name', code)} {q}주 (현재가 {px:,.0f} ≤ 손절가 {o['stop']:,.0f})")
                    self.reduce_owned(code, q)

    def job_close(self) -> None:
        today = now_kst().date()
        plan = self.plan(next_trading_day(today)) or self.plan(today)
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        H = acct["holdings"]
        owned = self.S.st["owned"]
        for code in list(owned):                               # 실제 잔고에 맞춤(손절·사람이 판 경우)
            q = H.get(code, {}).get("qty", 0)
            if q <= 0:
                del owned[code]
            elif q < owned[code]["qty"]:
                owned[code]["qty"] = q
        eqh = self.S.st["eq_hist"]
        prev = eqh.get(str(prev_trading_day(today)))
        eqh[str(today)] = B["total"]
        for k_ in sorted(eqh)[:-400]:
            del eqh[k_]
        self.S.save()
        fills = [f for f in self.kis.fills(today) if f["filled"] > 0]
        L = [f"📊 {today} 마감 · 전체 {B['total'] / 1e4:,.0f}만원" + (f" ({(B['total'] / prev - 1) * 100:+.2f}%)" if prev else "")]
        if fills:
            L.append("체결: " + ", ".join(f"{'매수' if f['side'] == 'buy' else '매도'} {self.name(plan, f['code'])} {f['filled']}주@{f['avg']:,.0f}"
                                         for f in fills))
        kr_val = sum(H[c]["value"] for c in owned if c in H)
        L.append(f"한국 주식 {len(owned)}종목 · 전체의 {kr_val / B['total'] * 100:.1f}%")
        for c, o in owned.items():
            h = H.get(c)
            if h:
                L.append(f"  {o.get('name', c)} {h['qty']}주 {(h['price'] / h['avg'] - 1) * 100 if h['avg'] else 0:+.1f}% · 손절 {o['stop']:,.0f}")
        for key, code in ETF.items():
            if code in H:
                L.append(f"{ETF_NAME[code]} 전체의 {H[code]['value'] / B['total'] * 100:.1f}%")
        L.append(f"현금(증권) {acct['cash_d2'] / 1e4:,.0f}만")
        if self.up and self.env == "real":
            L.append(f"업비트 {acct['up_total'] / 1e4:,.0f}만 (비트코인 {acct['btc_val'] / 1e4:,.0f}만)")
        if plan:
            miss = [p for p in plan["positions"] if not p["exit"] and p["sym"].split(".")[0] not in owned]
            if miss:
                L.append(f"모델에는 있으나 계좌에 없는 종목 {len(miss)}개(시가 조건으로 못 샀거나 시작 전 매수분 — 따라 사지 않음)")
        if self.S.st["halt"]:
            L.append(f"⏸ 멈춤 상태: {self.S.st['halt_reason']}")
        self.tell("\n".join(L))

    def job_btc(self) -> None:
        sig = btc_signal(self.up)
        if sig is None:
            self.alert_once("btcsig", "⚠ 비트코인 시세를 받지 못해 오늘은 비트코인 몫을 그대로 둡니다.")
            return
        prev = self.S.st.get("btc_on")
        self.S.st["btc_on"] = sig["on"]
        self.S.save()
        changed = prev is not None and prev != sig["on"]
        if not (self.up and self.env == "real"):
            if changed:
                self.tell(f"₿ 비트코인 200일선 {'위로' if sig['on'] else '아래로'} ({sig['date']} 종가, {sig['gap'] * 100:+.1f}%) → "
                          f"실전이었다면 업비트 {'매수' if sig['on'] else '전량 매도'}")
            return
        bal = self.up.balances()
        krw = bal.get("KRW", (0, 0))[0]
        qty = bal.get("BTC", (0, 0))[0]
        px = self.up.price()
        val = qty * px
        if sig["on"] and not self.S.st["halt"] and krw > 10_000 and val < 0.5 * (krw + val):
            amt = krw * 0.995
            if self.dry:
                self.S.log(f"[시험] 업비트 매수 {amt:,.0f}원")
                return
            try:
                self.up.buy_krw(amt)
                self.S.journal({"key": f"btc|buy|{sig['date']}", "job": "btc", "code": "KRW-BTC", "side": "buy", "krw": amt, "ok": True})
                self.tell(f"₿ 비트코인 매수 {amt / 1e4:,.0f}만원 (200일선 위 {sig['gap'] * 100:+.1f}%)")
            except UpbitError as e:
                self.tell(f"⚠ 업비트 매수 실패: {e}")
        elif not sig["on"] and val > 5_000:
            if self.dry:
                self.S.log(f"[시험] 업비트 매도 {qty:.8f}")
                return
            try:
                self.up.sell(qty)
                self.S.journal({"key": f"btc|sell|{sig['date']}", "job": "btc", "code": "KRW-BTC", "side": "sell", "qty": qty, "ok": True})
                self.tell(f"₿ 비트코인 전량 매도 {val / 1e4:,.0f}만원 (200일선 아래 {sig['gap'] * 100:+.1f}%)")
            except UpbitError as e:
                self.tell(f"⚠ 업비트 매도 실패: {e}")

    # ───── 텔레그램 명령 ─────
    def poll_commands(self) -> None:
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        if not tok or not chat:
            return
        try:
            r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates", params={"offset": self.S.st["tg_offset"] + 1, "timeout": 0}, timeout=15)
            ups = r.json().get("result", [])
        except (requests.RequestException, ValueError):
            return
        for u in ups:
            self.S.st["tg_offset"] = max(self.S.st["tg_offset"], u["update_id"])
            m = u.get("message") or {}
            if str(m.get("chat", {}).get("id")) != str(chat):
                continue
            t = (m.get("text") or "").strip().split()[0].lower() if m.get("text") else ""
            if t in ("/stop", "/멈춤"):
                self.S.st["halt"], self.S.st["halt_reason"] = True, "텔레그램 명령"
                self.S.save()
                self.tell("⏸ 멈춤: 신규 매수·리밸런싱·비트코인 매수를 하지 않습니다. 손절·규칙 매도는 계속합니다. /재개 로 풀기")
            elif t in ("/resume", "/재개"):
                self.S.st["halt"], self.S.st["halt_reason"], self.S.st["err"] = False, "", 0
                self.S.save()
                self.tell("▶ 재개했습니다.")
            elif t in ("/status", "/상태"):
                self.tell(self.status_text())
            elif t in ("/plan", "/계획"):
                p = self.plan(next_trading_day(now_kst().date()) if now_kst().hour >= 16 else now_kst().date())
                self.tell(self.plan_summary(p) if p else "아직 계획이 없습니다.")
            elif t in ("/help", "/도움", "/start"):
                self.tell("명령: /상태 /계획 /멈춤 /재개")
        self.S.save()

    def status_text(self) -> str:
        try:
            acct = self.account()
            B = self.bases(acct, W)
            eq = f"전체 {B['total'] / 1e4:,.0f}만원 · 현금(증권) {acct['cash_d2'] / 1e4:,.0f}만"
        except (KISError, UpbitError) as e:
            eq = f"잔고 조회 실패: {e}"
        d = str(now_kst().date())
        return (f"{'모의투자' if self.env == 'paper' else '실전'} · {'⏸ 멈춤(' + self.S.st['halt_reason'] + ')' if self.S.st['halt'] else '▶ 작동 중'}\n{eq}\n"
                f"자동매매 보유 {len(self.S.st['owned'])}종목 · 오늘 끝낸 작업: {', '.join(self.S.st['done'].get(d, [])) or '없음'}")

    # ───── 상주 ─────
    def run_job(self, name: str, fn) -> None:
        try:
            fn()
            self.S.st["err"] = 0
        except Exception as e:  # noqa: BLE001
            self.S.log(f"작업 {name} 오류: {e!r}\n{traceback.format_exc()}")
            self.S.st["err"] += 1
            self.tell(f"⚠ {name} 작업 오류: {type(e).__name__}: {str(e)[:200]}")
            if self.S.st["err"] >= 5 and not self.S.st["halt"]:
                self.S.st["halt"], self.S.st["halt_reason"] = True, "연속 오류 5번"
                self.tell("⏸ 오류가 이어져 자동으로 멈췄습니다(손절 감시는 계속). 확인 뒤 /재개")
        finally:
            self.S.save()

    def loop(self) -> None:
        self.tell(f"🤖 자동매매 시작 · {'모의투자' if self.env == 'paper' else '⚠ 실전'} · 업비트 {'연결' if self.up and self.env == 'real' else '주문 안 함'}"
                  f"{f' · 운용 한도 {self.limit / 1e4:,.0f}만원' if self.limit else ''}")
        sched = [("preopen", dt.time(8, 35), dt.time(8, 58), self.job_preopen), ("buys", dt.time(9, 0, 30), dt.time(9, 4), self.job_buys),
                 ("cancel", dt.time(9, 6), dt.time(9, 30), self.job_cancel), ("sweep", dt.time(9, 10), dt.time(10, 0), self.job_sweep),
                 ("rebalance", dt.time(9, 15), dt.time(11, 0), self.job_rebalance), ("close", dt.time(15, 40), dt.time(18, 0), self.job_close)]
        last_mon = last_poll = 0.0
        while True:
            n = now_kst()
            d, t = n.date(), n.time()
            if time.time() - last_poll > 10:
                last_poll = time.time()
                self.poll_commands()
            if d.isoformat() not in self.S.st["done"]:
                self.n_orders = 0
            if dt.time(9, 3) <= t < dt.time(12, 0) and not self.S.done("btc"):
                self.S.mark("btc")
                self.run_job("btc", self.job_btc)
            if is_trading_day(d):
                for name, t0, t1, fn in sched:
                    if t0 <= t < t1 and not self.S.done(name):
                        self.S.mark(name)
                        self.run_job(name, fn)
                if dt.time(9, 1) <= t < dt.time(15, 19, 30) and time.time() - last_mon > 20:
                    last_mon = time.time()
                    self.run_job("monitor", self.monitor_once)
                if (t >= dt.time(16, 20) and t < dt.time(21, 0)) or (dt.time(7, 10) <= t < dt.time(8, 25)):
                    target = next_trading_day(d) if t >= dt.time(12, 0) else d
                    tried = self.S.st["plan_try"].get(str(target), 0)
                    if self.plan(target) is None and time.time() - tried > 50 * 60:
                        self.S.st["plan_try"] = {str(target): time.time()}
                        self.S.save()
                        self.run_job("plan", self.make_plan)
            time.sleep(2)


def btc_signal(up: Upbit | None = None) -> dict | None:
    """비트코인(원화) 마지막 완성 일봉 종가 vs 200일선 — tools/live.py와 같은 계산(야후), 안 되면 업비트 일봉."""
    try:
        import pandas as pd
        import yfinance as yf
        start = (dt.date.today() - dt.timedelta(days=500)).isoformat()
        p = yf.download(["BTC-USD", "KRW=X"], start=start, progress=False, auto_adjust=False)["Close"]
        btc, fx = p["BTC-USD"].dropna(), p["KRW=X"].dropna()
        btc = btc[btc.index.date < dt.datetime.now(dt.timezone.utc).date()]
        cal = pd.date_range(btc.index[0], btc.index[-1], freq="D")
        k = btc.reindex(cal).ffill() * fx.reindex(cal).ffill().bfill()
        ma = k.rolling(200, min_periods=200).mean()
        if ma.notna().sum() > 0:
            return {"date": str(k.index[-1].date()), "on": bool(k.iloc[-1] > ma.iloc[-1]), "gap": float(k.iloc[-1] / ma.iloc[-1] - 1), "src": "yahoo"}
    except Exception:  # noqa: BLE001
        pass
    try:
        u = up or Upbit("", "")
        c = u.daily_closes()
        today = now_kst().date().isoformat()
        c = [x for x in c if x[0] < today]
        if len(c) >= 200:
            ma = sum(x[1] for x in c[-200:]) / 200
            return {"date": c[-1][0], "on": c[-1][1] > ma, "gap": c[-1][1] / ma - 1, "src": "upbit"}
    except Exception:  # noqa: BLE001
        pass
    return None


def check(order_test: bool = False) -> int:
    """연결 점검. order_test=True(모의투자에서만): 단기채 ETF 1주를 현재가보다 10% 낮게 주문했다가 바로 취소해 주문·취소 API를 확인."""
    load_env()
    ok = True
    env = os.environ.get("KIS_ENV", "paper")
    print(f"설정 폴더 {HOME} · 모드 {'모의투자' if env == 'paper' else '실전'}")
    for k in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_CANO", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DART_API_KEY"):
        print(f"  {k}: {'있음' if os.environ.get(k) else '없음'}")
    try:
        tr = Trader()
        b = tr.kis.balance()
        print(f"  ✓ 증권 잔고 조회: 총평가 {b['total']:,.0f}원 · 보유 {len(b['holdings'])}종목 · D+2 현금 {b['cash_d2']:,.0f}원")
        p = tr.kis.price("360750")
        print(f"  ✓ 현재가 조회: S&P500 ETF {p['prpr']:,.0f}원")
        print(f"  ✓ 주문 가능 금액: {tr.kis.buyable():,.0f}원")
        f = tr.kis.fills()
        print(f"  ✓ 오늘 주문 조회: {len(f)}건")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"  ✗ 증권 API: {e}")
        return 1
    if tr.up:
        try:
            bal = tr.up.balances()
            print(f"  ✓ 업비트 잔고 조회: 원화 {bal.get('KRW', (0, 0))[0]:,.0f}원 · 비트코인 {bal.get('BTC', (0, 0))[0]:.6f}"
                  + (" (모의 단계라 업비트 주문은 내지 않음)" if env == "paper" else ""))
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  ✗ 업비트: {e} (서버 IP를 업비트 API 허용 IP에 등록했는지 확인)")
    else:
        print("  · 업비트 키 없음 → 비트코인 몫은 알림만")
    if order_test:
        if env != "paper":
            print("  · 주문 시험은 모의투자에서만 합니다")
        else:
            try:
                px = tr.kis.price("153130")["prpr"]
                lim = floor_tick(px * 0.9, etf=True)
                r = tr.kis.order("153130", "buy", 1, lim)
                print(f"  ✓ 주문 접수: 단기채 ETF 1주 {lim:,}원 → 주문번호 {r['odno']}")
                time.sleep(2)
                tr.kis.cancel(r["odno"], r["orgno"])
                print("  ✓ 취소 접수")
                time.sleep(2)
                f = [x for x in tr.kis.fills() if x["odno"] == r["odno"]]
                print(f"  ✓ 주문 조회: {f[0] if f else '목록에 아직 없음(장 시간 외에는 접수만 될 수 있음)'}")
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f"  ✗ 주문·취소 시험: {e}")
    s = btc_signal(tr.up)
    print(f"  {'✓' if s else '✗'} 비트코인 신호: {s}")
    tr.tell("🔧 연결 점검 메시지입니다. 이 메시지가 보이면 텔레그램 연결은 정상입니다.")
    print("  ✓ 텔레그램 점검 메시지 보냄(안 오면 토큰·채팅 번호 확인)")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "plan", "job", "run"])
    ap.add_argument("name", nargs="?", default="")
    ap.add_argument("--dry", action="store_true", help="주문을 내지 않고 기록만")
    ap.add_argument("--order", action="store_true", help="check와 함께: 모의투자에서 주문·취소 시험")
    a = ap.parse_args()
    if a.cmd == "check":
        return check(a.order)
    tr = Trader(dry=a.dry)
    if a.cmd == "plan":
        return 0 if tr.make_plan() else 1
    if a.cmd == "job":
        fn = {"preopen": tr.job_preopen, "buys": tr.job_buys, "cancel": tr.job_cancel, "sweep": tr.job_sweep, "rebalance": tr.job_rebalance,
              "monitor": tr.monitor_once, "close": tr.job_close, "btc": tr.job_btc}.get(a.name)
        if not fn:
            print("작업 이름: preopen, buys, cancel, sweep, rebalance, monitor, close, btc")
            return 2
        fn()
        return 0
    tr.loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
