# -*- coding: utf-8 -*-
"""한 계좌 자동매매 실행기 — 클라우드 서버에서 상주(systemd)하며 한국투자증권 계좌 하나에 주문을 냅니다.

전략(계획 파일의 값을 씀, 지금은 tools/live.py): 한국 돌파 70% + 나스닥100 ETF 15% + MSTR 15%(미국 장에서 통합증거금으로).
자본 크기: 주문할 때마다 계좌를 다시 조회해 '자동매매가 관리하는 자산 총평가액 × 비중'으로 정합니다
(수익·손실·입금이 바로 반영. 사람이 직접 산 종목은 총액에서 빼고 건드리지 않음).

하루 흐름(한국 시간, 개장일. 시각은 그날 개장 O·마감 C 기준 — 보통 O=09:00, C=15:30, 새해 첫 거래일 O=10:00):
  전날 C+50분~21:00   주문 계획 만들기(tools/live.py, 그날 종가 기준) → 텔레그램 '다음 거래일 자동 주문 예정'
  07:10~O-10분        계획이 없으면 다시 시도(끝내 없으면 그날 신규 매수 쉼, 손절 감시는 계속)
  O-25분              규칙 매도(장전 동시호가 시장가) · 장부에 없는 자동매매 종목 정리 · 매수 자금 마련(쉬는 돈 ETF 매도)
  O+30초              시가 확인 → 매수(시가 ≤ 지정가, 시가 > 손절가일 때만 지정가. 빠진 수만큼 예비 종목. VI로 시가가 늦으면 몇 분 기다림)
  O~C-10분            장전 작업을 못 한 날(꺼짐·장애)이면 지금이라도 손절가·팔 종목을 장부대로 맞춤
  O+6분               미체결 매수 취소 · 체결분 기록(취소가 확인될 때까지 다시)
  O+10분              남은 현금 → 목표 비중에 모자란 곳(나스닥 ETF·한국 몫 쉬는 돈)부터 채움(입금도 이렇게 반영)
  O+15분              (매월 첫 거래일·처음 시작한 날) 리밸런싱: 나스닥100 ETF 15 · MSTR 몫 15(밤에 못 산 몫은 단기채) · 한국 몫 70(주식+쉬는 돈)
  O+40초~C-30초       손절 감시(별도 스레드: 실전 약 3초, 모의 약 10초마다. 다른 작업 중에도 멈추지 않음)
  C-25분              장중 손절·매도로 생긴 현금 → 목표 비중대로
  C+10분              잔고 대조·하루 보고
개장이 O+5분까지 안 되면 1시간 늦은 개장(수능일 등)으로 보고 그날 시각을 모두 1시간 미룸, 그 뒤에도 안 되면 휴장.
가격 기준: 액면분할·권리락 등으로 모델 종가와 증권사 기준가가 다르면 그 비율로 손절가를 맞춤(신호 뒤 바뀐 종목은 사지 않음).

안전장치: 모의투자 기본(KIS_ENV=paper) · 실전은 ALLOW_REAL=yes 필요 · 텔레그램 /멈춤(신규 매수·리밸런싱 중지, 손절·규칙 매도는 계속)
· 텔레그램 /대시보드: 단추로 요약·보유·손익·주문·신호·오류·설정을 보는 메시지 한 장(멈춤·재개는 확인 단추로만, tools/tg_dash.py)
· 작업은 하루 한 번(증권사·통신 장애면 시간 안에서 될 때까지, 그 밖의 오류는 최대 3번) · 주문 전에 '보내는 중' 기록 → 재시작·끊김에도 같은 주문 두 번 안 냄
· 주문 하나·하루 주문 수 한도 · 작업 오류 5번 연속이면 자동 멈춤 · 휴장일은 증권사 휴장일 조회(실전) + 개장 확인
· 오래된 계획(전 개장일 종가 기준이 아닌 것)으로는 주문하지 않음 · 모의투자와 실전은 기록을 따로 둠(계좌별 폴더)

사용:
  python tools/autotrade.py check [--order]   # 연결 점검(주문 없음). --order: 모의투자에서 1주 주문·취소 시험(장 시간)
  python tools/autotrade.py plan              # 주문 계획 만들기(주문 없음)
  python tools/autotrade.py job 이름 [--dry]   # 작업 하나만(preopen, catchup, buys, cancel, sweep, rebalance, monitor, close)
  python tools/autotrade.py run               # 상주 실행(서버)
설정: $AUTOTRADE_HOME/.env (기본 ~/autotrade/.env) — 키·계좌번호는 여기에만. 이 저장소(공개)에는 절대 넣지 않음.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from kis import KIS, KISError, ceil_tick, env_config, floor_tick, tick_etf, transient  # noqa: E402
import tg_dash as TD  # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
W = {"KR": 0.70, "NDX": 0.15, "MSTR": 0.15}   # tools/live.py와 같음(계획 파일 값을 우선). MSTR = 미국 주식(통합증거금으로 원화 매수)
US_SYM = "MSTR"
ET = None                                    # 미국 동부 시간대(처음 쓸 때 불러옴)
ETF = {"SPX": "360750", "GOLD": "411060", "USD": "261240", "NDX": "133690", "KTB": "148070", "BOND": "153130"}
ETF_NAME = {"360750": "S&P500 ETF", "411060": "금현물 ETF", "261240": "달러선물 ETF", "133690": "나스닥100 ETF",
            "148070": "국고채10년 ETF", "153130": "단기채 ETF"}
PROBE = "069500"              # 개장 확인용(KODEX 200)
MAX_STOCK_PCT = 0.16          # 종목 하나 매수 한도: 관리 자산의 16%(모델 최대 = 한국 몫 70% × 20% = 14%)
MAX_ETF_PCT = 0.90            # ETF 주문 하나 한도: 관리 자산의 90%(처음 시작한 날 단기채 = 한국 몫 쉬는 돈 69% + MSTR 몫 15% ≈ 84%를 한 번에 사는 경우)
MAX_ORDERS_DAY = 60            # 매수·ETF 주문 한도(손절·규칙 매도는 이 한도에 걸리지 않음)
TOPUP_KEEP = 15                # 장중 10분마다 채우기는 한도에서 이만큼을 남기고 멈춤(마감 전 배분·다른 작업 몫)
SELL_WAIT = (3, 3, 10, 30, 60, 120)   # 팔아야 할 종목이 안 팔리면 이 간격(초)으로 팔릴 때까지 계속
UNSURE_POLLS = 2               # 응답이 끊겨 접수 여부를 모르는 매수: 다시 내기 전에 주문 목록을 이만큼 더(3초 간격) 찾고, 그래도 없으면 잔고를 봄(체결됐으면 잔고에 있음)
HOME = Path(os.environ.get("AUTOTRADE_HOME", str(Path.home() / "autotrade")))
EXTRA_CLOSED = {dt.date(2026, 6, 3)}          # 달력 라이브러리가 모를 수 있는 휴장(실전은 증권사 휴장일 조회가 우선)
FIXED_CLOSED = ((1, 1), (3, 1), (5, 1), (5, 5), (6, 6), (8, 15), (10, 3), (10, 9), (12, 25), (12, 31))   # 양력 고정 휴장일


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def today() -> dt.date:
    return now_kst().date()


def at(d: dt.date, t: dt.time, minutes: float = 0) -> dt.datetime:
    return dt.datetime.combine(d, t, KST) + dt.timedelta(minutes=minutes)


def replace_file(tmp: Path, dst: Path) -> None:
    """임시 파일을 원자적으로 바꿔 넣기. 윈도우에선 다른 프로세스가 그 파일을 읽는 순간 잠깐 막히므로 몇 번 다시 시도."""
    for i in range(40):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if i == 39:
                raise
            time.sleep(0.05)


def read_text(p: Path, encoding: str = "utf-8") -> str:
    """읽기. 윈도우에선 다른 프로세스가 그 파일을 막 바꿔 넣는 순간 잠깐 '권한 없음'이 나므로 몇 번 다시 시도."""
    for i in range(40):
        try:
            return p.read_text(encoding=encoding)
        except PermissionError:
            if i == 39:
                raise
            time.sleep(0.05)
    return ""


def write_json(p: Path, obj) -> None:
    tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, default=str), encoding="utf-8")
    replace_file(tmp, p)


def write_status(state: str, detail: str = "", folder: str = "", env: str = "") -> None:
    """대시보드가 보는 실행기 상태(모드·기록 폴더·살아 있는지)."""
    try:
        (HOME / "data").mkdir(parents=True, exist_ok=True)
        write_json(HOME / "data" / "status.json", {"t": now_kst().isoformat(timespec="seconds"), "pid": os.getpid(), "state": state,
                                                   "detail": detail, "folder": folder, "env": env or os.environ.get("KIS_ENV", "paper")})
    except OSError:
        pass


def env_mtime() -> float:
    f = HOME / ".env"
    return f.stat().st_mtime if f.exists() else 0.0


# ─────────────────────────────── 설정·기록 ───────────────────────────────
def load_env() -> None:
    f = HOME / ".env"
    if f.exists():
        for line in read_text(f, "utf-8-sig").splitlines():      # 메모장이 붙이는 BOM도 처리
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.split(" #")[0].split("\t#")[0].strip().strip('"').strip("'")     # 줄 끝 설명(# ...)은 값이 아님
                os.environ.setdefault(k.strip(), v)


class Store:
    """기록 폴더: 계좌별(모의/실전·계좌번호 끝 4자리)로 따로. 시세 캐시는 함께 씀."""

    def __init__(self, home: Path, env: str, cano: str):
        self.home = home
        self.d = home / "data" / f"{env}-{(cano or 'x')[-4:]}"
        self.cache = home / "data" / "cache"
        for p in (self.d / "plans", self.d / "journal", self.d / "logs", self.d / "live_state", self.cache):
            p.mkdir(parents=True, exist_ok=True)
        self.sf = self.d / "state.json"
        self.lock = threading.RLock()
        self._bak_t = 0.0
        self.st = self._load()
        if not self.st:                              # 새 계좌 폴더는 멈춤으로 시작 → 대시보드 [자동매매 시작]이나 텔레그램 /재개로 켬
            self.st["halt"], self.st["halt_reason"] = True, "시작 전 — 대시보드 [자동매매 시작] 또는 텔레그램 /재개"
        for k, v in (("halt", False), ("halt_reason", ""), ("tg_offset", 0), ("jobs", {}), ("owned", {}), ("eq_hist", {}),
                     ("err", 0), ("plan_try", 0.0), ("init_done", False), ("alerts", {}), ("cal", {}), ("pending", {}),
                     ("live_start", ""), ("orders_day", {}), ("session", {}), ("must_sell", {}), ("booked", {}), ("tok_day", "")):
            self.st.setdefault(k, v)

    def _load(self) -> dict:
        """기록 읽기. 파일이 깨졌으면(정전 등) 바로 앞 저장본을 씀."""
        bak = self.sf.with_suffix(".bak")
        for f in (self.sf, bak):
            try:
                if f.exists():
                    return json.loads(read_text(f))
            except (ValueError, OSError) as e:
                print(f"기록 파일 {f.name} 읽기 실패: {e!r}", flush=True)
        if self.sf.exists() or bak.exists():
            raise SystemExit("기록 파일과 예비본이 모두 깨졌습니다. 보유 목록을 알 수 없어 멈춥니다(새로 시작하면 손절 감시가 빠짐).")
        return {}

    def save(self) -> None:
        with self.lock:
            tmp = self.sf.with_suffix(f".{threading.get_ident()}.tmp")
            txt = json.dumps(self.st, ensure_ascii=False, indent=1)
            try:
                for dst in [self.sf] + ([self.sf.with_suffix(".bak")] if time.time() - self._bak_t > 60 else []):     # 예비본은 1분에 한 번
                    with open(tmp, "w", encoding="utf-8") as fh:
                        fh.write(txt)
                        fh.flush()
                        os.fsync(fh.fileno())
                    replace_file(tmp, dst)
                    if dst != self.sf:
                        self._bak_t = time.time()
            except OSError as e:                             # 디스크가 가득 차도 손절·매도는 계속(메모리의 기록으로)
                print(f"기록 저장 실패: {e!r}", flush=True)

    def log(self, msg: str) -> None:
        line = f"{now_kst():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        try:
            with self.lock, open(self.d / "logs" / f"{now_kst():%Y-%m}.log", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def journal(self, rec: dict) -> None:
        rec = dict(rec, t=now_kst().isoformat(timespec="seconds"))
        with self.lock, open(self.d / "journal" / f"{today():%Y-%m-%d}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def today_journal(self) -> list[dict]:
        f = self.d / "journal" / f"{today():%Y-%m-%d}.jsonl"
        if not f.exists():
            return []
        with self.lock:
            out = []
            for x in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    out.append(json.loads(x))
                except ValueError:                            # 쓰다 끊긴 줄·빈 줄
                    continue
            return out

    def job(self, name: str) -> dict:
        with self.lock:
            d = str(today())
            j = self.st["jobs"].setdefault(d, {}).setdefault(name, {"status": "", "n": 0, "t": 0.0})
            for k in sorted(self.st["jobs"])[:-10]:
                del self.st["jobs"][k]
            return j


# ─────────────────────────────── 실행기 ───────────────────────────────
class Trader:
    def __init__(self, dry: bool = False):
        load_env()
        self.env = os.environ.get("KIS_ENV", "paper")
        if self.env == "real" and os.environ.get("ALLOW_REAL", "").lower() != "yes":
            raise SystemExit("실전(KIS_ENV=real)은 .env에 ALLOW_REAL=yes가 있어야 합니다.")
        self.S = Store(HOME, self.env, env_config()["cano"])
        self.dry = dry
        self.kis = KIS.from_env(self.S.d / "kis_token.json")
        self._last_mon_alert = 0.0
        self._shrink: dict[str, tuple] = {}          # 보유 목록보다 잔고가 적게 보이는 종목: (수량, 이어진 횟수, 처음 본 시각)
        self._env_t = env_mtime()
        self._snap: dict = {}
        self._snap_t = self._pub_t = self._intra_t = 0.0
        (self.S.d / "cmd").mkdir(exist_ok=True)
        (self.S.d / "intraday").mkdir(exist_ok=True)
        self._plan_thread: threading.Thread | None = None
        self._sell_try: dict[str, list] = {}          # 팔아야 할 종목: [날짜, 시도 횟수, 다음 시도 시각]
        self._beat = {"main": time.time(), "mon": time.time()}
        self._tq: queue.Queue = queue.Queue()
        threading.Thread(target=self._tell_loop, name="telegram", daemon=True).start()
        self._jobs = {"preopen": self.job_preopen, "catchup": self.job_catchup, "buys": self.job_buys, "cancel": self.job_cancel, "sweep": self.job_sweep,
                      "rebalance": self.job_rebalance, "sweep_pm": self.job_sweep, "close": self.job_close}

    # ───── 알림 ─────
    def tell(self, text: str) -> None:
        """알림은 따로 도는 스레드가 보냄(텔레그램이 느리거나 끊겨도 주문·손절 감시가 기다리지 않게)."""
        self.S.log("텔레그램: " + text.replace("\n", " / ")[:300])
        self._tq.put(text)

    def _tell_loop(self) -> None:
        while True:
            text = self._tq.get()
            try:
                self._tell_now(text)
            except Exception as e:  # noqa: BLE001
                self.S.log(f"텔레그램 오류 {type(e).__name__}")
            finally:
                self._tq.task_done()

    def flush(self, sec: float = 60) -> None:
        """한 번만 실행하는 명령(check, plan, job)이 끝나기 전에 알림을 마저 보냄."""
        t = time.time() + sec
        while self._tq.unfinished_tasks and time.time() < t:
            time.sleep(0.2)

    def _tell_now(self, text: str) -> None:
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        if not tok or not chat:
            return
        tag = "🧪모의 " if self.env == "paper" else ""
        for i in range(0, len(text), 3800):
            for _ in range(3):
                try:
                    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                                      data={"chat_id": chat, "text": (tag if i == 0 else "") + text[i:i + 3800]}, timeout=20)
                    if r.status_code == 200:
                        break
                except requests.RequestException as e:
                    self.S.log(f"텔레그램 실패 {type(e).__name__}")
                time.sleep(2)

    def alert_once(self, key: str, text: str) -> None:
        d = str(today())
        with self.S.lock:
            if self.S.st["alerts"].get(key) == d:
                return
            self.S.st["alerts"][key] = d
            for k in [k for k, v in self.S.st["alerts"].items() if v != d]:
                del self.S.st["alerts"][k]
        self.S.save()
        self.tell(text)

    # ───── 달력·장 시간 ─────
    def is_open(self, d: dt.date) -> bool:
        k = str(d)
        cal = self.S.st["cal"]
        if k in cal:
            return bool(cal[k])
        if d.weekday() >= 5:
            return False
        if self.env == "real" and not self.dry:
            try:
                got = self.kis.holidays(d)
                if k in got:
                    with self.S.lock:
                        cal.update(got)
                        for x in sorted(cal)[:-150]:
                            del cal[x]
                    self.S.save()
                    return bool(cal[k])
            except KISError as e:
                self.S.log(f"휴장일 조회 실패 → 달력 라이브러리: {e}")
        return d not in kr_holidays({d.year})

    def prev_open(self, d: dt.date) -> dt.date:
        x = d - dt.timedelta(days=1)
        while not self.is_open(x):
            x -= dt.timedelta(days=1)
        return x

    def next_open(self, d: dt.date) -> dt.date:
        x = d + dt.timedelta(days=1)
        while not self.is_open(x):
            x += dt.timedelta(days=1)
        return x

    def first_open_of_month(self, d: dt.date) -> bool:
        return self.is_open(d) and self.prev_open(d).month != d.month

    def session(self, d: dt.date) -> tuple[dt.datetime, dt.datetime]:
        """(개장, 마감) 시각. 새해 첫 거래일은 10:00 개장. 그 밖의 늦은 개장은 감지하거나 .env SESSION_OVERRIDES로."""
        k = str(d)
        ov = self.S.st["session"].get(k)
        if ov:
            return at(d, dt.time.fromisoformat(ov[0])), at(d, dt.time.fromisoformat(ov[1]))
        for item in (os.environ.get("SESSION_OVERRIDES") or "").split(","):      # 예: 2027-11-18=10:00-16:30
            if "=" in item and item.split("=")[0].strip() == k:
                o, c = item.split("=")[1].strip().split("-")
                return at(d, dt.time.fromisoformat(o)), at(d, dt.time.fromisoformat(c))
        if self.prev_open(d).year != d.year:
            return at(d, dt.time(10, 0)), at(d, dt.time(15, 30))
        return at(d, dt.time(9, 0)), at(d, dt.time(15, 30))

    def schedule(self, d: dt.date) -> list[tuple[str, dt.datetime, dt.datetime]]:
        o, c = self.session(d)
        m = lambda base, a: base + dt.timedelta(minutes=a)  # noqa: E731
        first = not self.S.st["init_done"]                 # 처음 배분은 장 중 언제 시작해도 바로(마감 25분 전까지)
        return [("preopen", m(o, -25), m(o, -2)), ("catchup", m(o, 0), m(c, -10)), ("buys", m(o, 0.5), m(o, 5)), ("cancel", m(o, 6), m(o, 40)),
                ("sweep", m(o, 10), m(o, 60)), ("rebalance", m(o, 15), m(c, -25) if first else m(o, 120)), ("sweep_pm", m(c, -25), m(c, -15)),
                ("close", m(c, 10), m(c, 150))]

    def delay_session(self, d: dt.date, why: str) -> None:
        o, c = self.session(d)
        with self.S.lock:
            self.S.st["session"][str(d)] = [(o + dt.timedelta(hours=1)).time().isoformat("minutes"),
                                            (c + dt.timedelta(hours=1)).time().isoformat("minutes")]
            for k in sorted(self.S.st["session"])[:-20]:
                del self.S.st["session"][k]
            js = self.S.st["jobs"].setdefault(str(d), {})
            for name in ("preopen", "catchup", "buys", "cancel", "sweep", "rebalance"):   # 이미 낸 주문은 기록으로 막히고, 거절된 것만 다시
                js[name] = {"status": "", "n": 0, "t": 0.0}
        self.S.save()
        self.tell(f"⏰ {d} 개장이 늦어 1시간 늦은 개장으로 봅니다({why}). 오늘 작업 시각을 모두 1시간 미룹니다.")

    def mark_closed(self, d: dt.date, why: str) -> None:
        with self.S.lock:
            self.S.st["cal"][str(d)] = False
        self.S.save()
        self.tell(f"📅 {d} 휴장으로 판단했습니다({why}). 오늘은 주문하지 않습니다.")

    # ───── 계획 ─────
    def plan_for(self, d: dt.date) -> dict | None:
        """d일에 쓸 계획 = 전 개장일 종가 기준 계획(그보다 오래된 계획은 쓰지 않음)."""
        p = self.S.d / "plans" / f"{self.prev_open(d)}.json"
        if not p.exists():
            return None
        return json.loads(read_text(p))

    def idle_key(self, plan: dict | None) -> str:
        """쉬는 돈 ETF. 오늘 계획이 없으면 가장 최근 계획의 판단을 이어 씀(계획이 빠진 날 금↔단기채를 잘못 바꾸지 않게)."""
        if plan is None:
            fs = sorted(x for x in (self.S.d / "plans").glob("20*.json"))
            try:
                plan = json.loads(fs[-1].read_text(encoding="utf-8")) if fs else None
            except (ValueError, OSError):
                plan = None
        return (plan or {}).get("kr_idle", "BOND")

    def plan_after_close(self, d: dt.date) -> dict | None:
        p = self.S.d / "plans" / f"{d}.json"
        return json.loads(read_text(p)) if p.exists() else None

    def weights(self, plan: dict | None) -> dict:
        w = dict(plan["weights"]) if plan and plan.get("weights") else dict(W)
        if plan and plan.get("weights"):                       # 미국 몫 여부 등은 가장 최근 계획을 따름
            W.clear()
            W.update(w)
        if plan and plan.get("etf"):
            for k, v in plan["etf"].items():
                ETF[k] = v[0]
                ETF_NAME.setdefault(v[0], v[1])
        return w

    def make_plan(self, deadline: dt.datetime | None = None) -> bool:
        """tools/live.py로 계획을 만듦(시세가 아직이면 False). 파일 이름 = 기준 종가 날짜. deadline이 지나면 중단."""
        tmp = self.S.d / "plans" / "_new.json"
        tmp.unlink(missing_ok=True)
        start = os.environ.get("LIVE_START") or self.S.st["live_start"]
        first = not start
        if first:                                     # 처음: 계좌가 실제로 처음 매매할 날 = 모델 장부 시작(둘 다 빈 상태에서 출발)
            n = now_kst()
            d = n.date()
            start = str(d if (self.is_open(d) and n < self.session(d)[0]) else self.next_open(d))
        cmd = [sys.executable, str(ROOT / "tools" / "live.py"), "--dry", "--out", str(tmp), "--cache", str(self.S.cache),
               "--state", str(self.S.d / "live_state"), "--start", start]
        if os.environ.get("LIVE_NOW"):                # 시험용(설치 점검): 그 시각에 있었을 시세까지만으로 계산
            cmd += ["--now", os.environ["LIVE_NOW"]]
        limit = 3600.0 if deadline is None else max(60.0, (deadline - now_kst()).total_seconds())
        self.S.log(f"계획 만들기 시작(장부 시작 {start}, 제한 {limit / 60:.0f}분)")
        try:
            with open(self.S.d / "logs" / f"plan_{today():%Y-%m-%d}.log", "a", encoding="utf-8") as fh:
                r = subprocess.run(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT, timeout=limit, env=dict(os.environ))
        except subprocess.TimeoutExpired:
            self.alert_once("plantimeout", "⚠ 주문 계획 계산이 제한 시간을 넘어 중단했습니다. 다음 시각에 다시 시도합니다.")
            return False
        if r.returncode != 0 or not tmp.exists():
            self.S.log(f"계획 없음(종료 코드 {r.returncode}) — 시세가 아직이거나 오류, {self.S.d.name}/logs/plan_*.log 확인")
            if r.returncode != 0:
                self.alert_once("planerr", "⚠ 주문 계획 계산 중 오류가 났습니다. 다음 시각에 다시 시도합니다.")
            return False
        d = json.loads(tmp.read_text(encoding="utf-8"))
        replace_file(tmp, self.S.d / "plans" / f"{d['asof']}.json")
        if first:
            with self.S.lock:
                self.S.st["live_start"] = start
            self.S.save()
        self.tell(self.plan_summary(d))
        return True

    def start_plan(self, deadline: dt.datetime) -> None:
        if self._plan_thread and self._plan_thread.is_alive():
            return
        with self.S.lock:
            self.S.st["plan_try"] = time.time()
        self.S.save()

        def work() -> None:
            try:
                self.make_plan(deadline)
            except Exception as e:  # noqa: BLE001
                self.S.log(f"계획 오류: {e!r}\n{traceback.format_exc()}")
                self.alert_once("planexc", f"⚠ 주문 계획 오류: {type(e).__name__} — 다음 시각에 다시 시도")
        self._plan_thread = threading.Thread(target=work, name="plan", daemon=True)
        self._plan_thread.start()

    def plan_summary(self, d: dict) -> str:
        nm = d.get("names", {})
        w = self.weights(d)
        L = [f"🗓 다음 거래일 자동 주문 예정 ({d['asof']} 종가 기준)"]
        for o in d["orders"]:
            L.append(f"  매수 {nm.get(o['sym'], o['sym'])}: 지정가 {floor_tick(o['limit']):,} · 손절 {floor_tick(o['stop']):,} · 관리 자산의 {o['w'] * w['KR']:.1f}%")
        if d.get("backups"):
            L.append(f"  예비 {len(d['backups'])}개(위 매수가 시가 조건으로 빠질 때만)")
        for p in d["positions"]:
            if p["exit"]:
                L.append(f"  매도 {nm.get(p['sym'], p['sym'])}: {p['exit']} (시가)")
        if not d["orders"] and not any(p["exit"] for p in d["positions"]):
            L.append("  한국 주식 매매 없음")
        L.append(f"  쉬는 돈: {'금 ETF' if d.get('kr_idle') == 'GOLD' else '단기채 ETF'} · 새 진입 크기 ×{d['ddm']:g}"
                 f"{' · 월초 리밸런싱' if d.get('rebalance') else ''}")
        f = d.get("fund") or {}
        if f and not f.get("key"):
            L.append("  ⚠ DART 키가 없어 실적 조건(영업이익 감소 제외)이 꺼진 채 계산됐습니다 — .env의 DART_API_KEY 확인")
        if self.S.st["halt"]:
            L.append(f"  ⏸ 멈춤 상태: 신규 매수·리밸런싱 안 함 ({self.S.st['halt_reason']}) — /재개 로 풀기")
        return "\n".join(L)

    # ───── 금액 ─────
    def us_state(self) -> dict:
        """미국 몫(MSTR) 평가: {value(원), usd(원), qty, sellable, price($), rate, ok}. 조회 실패면 마지막 값(장부 시각 포함)을 씀."""
        if "MSTR" not in W:
            return {"value": 0.0, "usd": 0.0, "qty": 0, "sellable": 0, "price": 0.0, "rate": 0.0, "ok": True}
        last0 = self.S.st.get("us_last") or {}
        if not getattr(self, "_us_force", False):
            # 미국 잔고는 밤에만 바뀜 → 낮에는 10분에 한 번만 조회, 실패하면 30분 쉼(해외 조회가 느려도 국내 매매·멈춤 명령이 밀리지 않게)
            if last0.get("ok", True) and time.time() - float(last0.get("t", 0)) < 600:
                return dict(last0)
            if time.time() - getattr(self, "_us_fail_t", 0) < 1800:
                return dict(last0, ok=False)
        try:
            u = self.kis.us_balance()
            h = u["holdings"].get(US_SYM, {})
            rate = u["rate"] or float(self.S.st.get("us_last", {}).get("rate") or 0)
            if not rate and (h or u["usd_cash"]):
                raise KISError("RATE", "환율을 받지 못함", "us_bal")
            st = {"value": h.get("value_usd", 0.0) * rate, "usd": u["usd_cash"] * rate, "qty": h.get("qty", 0), "sellable": h.get("sellable", 0),
                  "price": h.get("price", 0.0), "rate": rate, "ok": True, "t": time.time()}
            with self.S.lock:
                self.S.st["us_last"] = st
            return st
        except Exception as e:  # noqa: BLE001
            self._us_fail_t = time.time()
            last = dict(self.S.st.get("us_last") or {"value": 0.0, "usd": 0.0, "qty": 0, "sellable": 0, "price": 0.0, "rate": 0.0, "t": 0})
            last["ok"] = False
            if time.time() - getattr(self, "_us_err_t", 0) > 3600:
                self._us_err_t = time.time()
                self.S.log(f"미국 잔고 조회 실패(마지막 값 사용): {e!r}")
            return last

    def account(self) -> dict:
        b = self.kis.balance()
        for _ in range(3):                                     # 보유가 있는데 잔고가 통째로 빈 응답이면 다시(주문 크기를 0으로 잘못 잡지 않게)
            if b["total"] > 0 and (b["holdings"] or not self.S.st["owned"]):
                break
            time.sleep(2)
            b = self.kis.balance()
        return self.with_managed(b)

    def with_managed(self, b: dict) -> dict:
        managed = set(self.S.st["owned"]) | set(self.S.st["pending"]) | set(ETF.values())
        other = sum(h["value"] for c, h in b["holdings"].items() if c not in managed)      # 사람이 직접 산 종목
        if "us" not in b:
            b["us"] = self.us_state()
        b["total_kr"] = b["total"]
        b["total"] = b["total"] + b["us"]["value"] + b["us"]["usd"]          # 총자산 = 국내 + 미국 MSTR + 달러 예수금(원화 환산)
        b["other"] = other
        b["managed"] = max(b["total"] - other, 0.0)
        self.snapshot(b)
        return b

    # ───── 대시보드용 상태 ─────
    def snapshot(self, b: dict) -> None:
        """잔고 스냅숏(대시보드). 장중이면 1분에 한 번 평가액을 장중 기록에 더함."""
        try:
            n = now_kst()
            owned, pend = self.S.st["owned"], self.S.st["pending"]
            hold = {}
            for c, h in b["holdings"].items():
                kind = "etf" if c in set(ETF.values()) else ("stock" if c in owned or c in pend else "other")
                o = owned.get(c) or pend.get(c) or {}
                hold[c] = {"name": ETF_NAME.get(c) or o.get("name") or h.get("name") or c, "qty": h["qty"], "avg": h["avg"], "price": h["price"],
                           "value": h["value"], "kind": kind, "stop": o.get("stop"), "since": o.get("since")}
            us = b.get("us") or {}
            if us.get("qty"):
                hold[US_SYM] = {"name": "스트래티지(MSTR)", "qty": us["qty"], "avg": 0, "price": us.get("price", 0), "value": us["value"], "kind": "us"}
            if us.get("usd", 0) > 1000:
                hold["USD"] = {"name": "달러 예수금", "qty": 0, "avg": 0, "price": 0, "value": us["usd"], "kind": "us"}
            self._snap = {"t": n.isoformat(timespec="seconds"), "total": b.get("total"), "managed": b.get("managed", b.get("total")),
                          "other": b.get("other", 0.0), "cash_d2": b.get("cash_d2"), "holdings": hold}
            self._snap_t = time.time()
            d = n.date()
            if self.is_open(d):
                o_t, c_t = self.session(d)
                if o_t <= n <= c_t + dt.timedelta(minutes=1) and time.time() - self._intra_t > 55:
                    self._intra_t = time.time()
                    with self.S.lock, open(self.S.d / "intraday" / f"{d}.jsonl", "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"t": n.strftime("%H:%M"), "v": round(self._snap["managed"] or 0)}) + "\n")
            self.publish(force=True)
        except Exception as e:  # noqa: BLE001
            self.S.log(f"스냅숏 실패: {e!r}")

    def publish(self, force: bool = False, state: str = "", detail: str = "") -> None:
        """대시보드가 읽는 live.json(3초에 한 번까지)."""
        if not force and time.time() - self._pub_t < 3:
            return
        self._pub_t = time.time()
        try:
            n = now_kst()
            d = n.date()
            op = self.is_open(d)
            ses = self.session(d) if op else None
            nxt = None
            if op:
                for name, t0, t1 in self.schedule(d):
                    j = self.S.st["jobs"].get(str(d), {}).get(name, {})
                    if name != "catchup" and j.get("status") != "done" and n < t1:
                        nxt = {"name": name, "t": t0.strftime("%H:%M")}
                        break
            plans = sorted(p.stem for p in (self.S.d / "plans").glob("20*.json"))
            st = state or ("멈춤" if self.S.st["halt"] else "작동 중")
            write_json(self.S.d / "live.json", {
                "t": n.isoformat(timespec="seconds"), "env": self.env, "state": st, "halt": self.S.st["halt"],
                "halt_reason": self.S.st["halt_reason"], "is_open": op,
                "session": [ses[0].strftime("%H:%M"), ses[1].strftime("%H:%M")] if ses else None,
                "jobs": {k: v.get("status") for k, v in self.S.st["jobs"].get(str(d), {}).items() if not k.startswith("_")},
                "next": nxt, "plans": plans[-5:], "live_start": self.S.st["live_start"], "init_done": self.S.st["init_done"],
                "err": self.S.st["err"], "snapshot": self._snap, "owned": self.S.st["owned"], "pending": self.S.st["pending"],
                "planning": bool(self._plan_thread and self._plan_thread.is_alive())})
            write_status(st, detail or (self.S.st["halt_reason"] if self.S.st["halt"] else ""), self.S.d.name, self.env)
        except Exception as e:  # noqa: BLE001
            self.S.log(f"상태 기록 실패: {e!r}")

    def cmd_loop(self) -> None:
        """멈춤·재개는 주 작업이 무엇을 하고 있든 2초 안에 반영(주 작업이 느린 조회·주문 중이어도)."""
        while True:
            time.sleep(2)
            try:
                self.commands(only=("halt", "resume"))
            except Exception as e:  # noqa: BLE001
                self.S.log(f"명령 받기 오류: {e!r}")

    def commands(self, only: tuple | None = None) -> None:
        """대시보드 명령(cmd 폴더의 파일): halt, resume, plan, reload, snapshot. only가 있으면 그 명령만(나머지는 주 작업이 처리)."""
        if not hasattr(self, "_cmd_lock"):
            self._cmd_lock = threading.Lock()
        with self._cmd_lock:
            self._commands(only)

    def _commands(self, only: tuple | None) -> None:
        for f in sorted((self.S.d / "cmd").glob("*.json")):
            try:
                c = json.loads(read_text(f)).get("cmd", "")
            except (ValueError, OSError):
                c = ""
            if only is not None and c not in only:
                continue
            f.unlink(missing_ok=True)
            self.S.log(f"대시보드 명령: {c}")
            if c == "halt":
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"] = True, "대시보드에서 멈춤"
                self.S.save()
                self.tell("⏸ 대시보드에서 멈춤: 신규 매수·리밸런싱을 하지 않습니다. 손절·규칙 매도는 계속합니다.")
            elif c == "resume":
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"], self.S.st["err"] = False, "", 0
                self.S.save()
                self.tell("▶ 대시보드에서 자동매매를 켰습니다.")
            elif c == "plan":
                self.start_plan(now_kst() + dt.timedelta(minutes=60))
            elif c == "snapshot":
                self.account()
            elif c == "reload":
                self.tell("🔄 설정을 다시 읽으려고 실행기를 다시 시작합니다.")
                raise SystemExit(3)
            self.publish(force=True)

    @staticmethod
    def bases(acct: dict, w: dict) -> dict:
        """자본 크기 = 지금 관리 자산 총평가액(매번 새로 조회). kr = 한국 돌파 몫 금액."""
        total = acct["managed"]
        return {"total": total, "kr": total * w["KR"]}

    def targets(self, acct: dict, w: dict, idle_key: str) -> dict:
        """ETF별 목표 금액: 고정 비중 ETF + 한국 몫 중 주식에 안 들어간 돈(쉬는 돈 ETF). 주식은 건드리지 않음."""
        B = self.bases(acct, w)
        H = acct["holdings"]
        stock_val = sum(H[c]["value"] for c in set(self.S.st["owned"]) | set(self.S.st["pending"]) if c in H)
        tgt = {ETF["BOND"]: 0.0, ETF["GOLD"]: 0.0}
        for key_, v in w.items():
            if key_ not in ("KR", "MSTR"):
                tgt[ETF[key_]] = tgt.get(ETF[key_], 0.0) + B["total"] * v
        tgt[ETF[idle_key]] += max(B["kr"] - stock_val, 0.0) * 0.99
        if "MSTR" in w:                                      # MSTR 몫 중 미국에 안 들어간 돈은 단기채로(오늘 밤 살 돈은 현금으로 남김)
            us = acct.get("us") or {}
            tgt[ETF["BOND"]] += max(B["total"] * w["MSTR"] - us.get("value", 0.0) - us.get("usd", 0.0) - self.us_reserve(acct, w), 0.0) * 0.99
        return tgt

    def us_plan(self) -> dict | None:
        """가장 최근 계획의 MSTR 판단(미국 종가 기준). 없으면 None."""
        fs = sorted(x for x in (self.S.d / "plans").glob("20*.json"))
        for f in reversed(fs[-3:]):
            try:
                m = json.loads(read_text(f)).get("mstr")
            except (ValueError, OSError):
                continue
            if m:
                return m
        return None

    def us_reserve(self, acct: dict, w: dict) -> float:
        """오늘 밤 MSTR을 더 살 예정이면 그 원화(통합증거금은 원화 예수금으로 삼). 아니면 0."""
        m = self.us_plan()
        if not m or "MSTR" not in w:
            return 0.0
        us = acct.get("us") or {}
        sleeve = acct["managed"] * w["MSTR"]
        if sleeve <= 0:
            return 0.0
        cur = us.get("value", 0.0) / sleeve
        if m["f"] - cur <= m.get("band", 0.10):
            return 0.0
        return max((m["f"] - cur) * sleeve - us.get("usd", 0.0), 0.0) * 1.01

    def basis(self, code: str, model_close: float) -> tuple[float, dict]:
        """(실제 기준가 ÷ 모델 종가, 시세). 평소 1. 액면분할·권리락이면 그 비율 → 지정가·손절가에 곱해 실제 가격에 맞춤."""
        px = self.kis.price(code)
        r = px["sdpr"] / model_close if px["sdpr"] > 0 and model_close > 0 else 1.0
        if abs(r - 1) > 0.02:
            self.alert_once(f"basis{code}", f"ℹ {self.name(None, code)}: 모델 종가 {model_close:,.0f} → 실제 기준가 {px['sdpr']:,.0f}"
                                            f"(×{r:.3f}, 분할·권리락 등). 손절가를 같은 비율로 맞춥니다.")
        return r, px

    # ───── 주문(기록·한도·중복 방지) ─────
    def find_sent(self, key: str, code: str, side: str, qty: int) -> dict | None:
        """보냈지만 응답을 못 받은 주문을 증권사 오늘 주문 목록에서 찾아 기록(우리가 아는 주문 번호는 뺌)."""
        J = self.S.today_journal()
        known = {r.get("odno") for r in J if r.get("odno")}
        qtys = {int(qty)} | {int(r["qty"]) for r in J if r.get("key") == key and r.get("stage") == "intent"}     # 다시 시도하며 수량이 바뀌었을 수 있음
        for f in self.kis.fills(today()):
            if f["code"] == code and f["side"] == side and f["qty"] in qtys and f["odno"] not in known and not f["orig"]:
                job, _, _, why = (key.split("|", 3) + ["", "", "", ""])[:4]     # 오늘 산 종목·자금 마련 판단이 이 기록도 세도록 작업·종목·방향을 함께 남김
                self.S.journal({"key": key, "job": job, "code": code, "side": side, "why": why, "qty": int(f["qty"]),
                                "ok": True, "odno": f["odno"], "orgno": f["orgno"], "recovered": True})
                self.S.log(f"끊겼던 주문 확인: {key} → {f['odno']}")
                return {"odno": f["odno"], "orgno": f["orgno"]}
        return None

    def send(self, job: str, code: str, side: str, qty: int, price: float = 0, market: bool = False, why: str = "",
             cap_value: float | None = None, meta: dict | None = None, fail: list | None = None) -> dict | None:
        """주문 하나. 실패하면 None(까닭은 fail 목록에 넣어 줌 — 여러 스레드가 함께 쓰므로 공용 변수에 두지 않음). 같은 key로 다시 불러도 이미 들어간 주문은 다시 내지 않음."""
        fail = [] if fail is None else fail
        key = f"{job}|{code}|{side}|{why}"
        J = self.S.today_journal()
        done = [r for r in J if r.get("key") == key and "ok" in r]
        if any(r["ok"] for r in done):
            self.S.log(f"이미 낸 주문: {key}")
            fail.append(KISError("DUP", "이미 낸 주문"))
            return None
        unsure = any(r.get("unsure") for r in done)                   # 앞서 응답이 끊겨 접수 여부를 끝내 확인 못 한 주문이 있음
        if any(r.get("key") == key and r.get("stage") == "intent" for r in J) and (not done or unsure) and not self.dry:
            got = self.find_sent(key, code, side, qty)                # 보내다 끊긴 주문: 증권사 주문 목록에서 찾기(늦게 나타났을 수 있음)
            if got:
                return got
            if side == "buy" and unsure:                              # 매수는 다시 내기 전에 더 확인(목록이 30초 넘게 늦으면 두 번 사던 틈을 막음)
                got = self.recheck_unsure_buy(key, code, qty, meta or {}, fail)
                if got is not None:
                    return got or None
        with self.S.lock:
            n_day = self.S.st["orders_day"].get(str(today()), 0)
            must = side == "sell" and job in ("monitor", "preopen")    # 꼭 팔아야 하는 주문은 한도로 막지 않음
            over = n_day >= MAX_ORDERS_DAY and not must
            if not over and not must:
                self.S.st["orders_day"] = {str(today()): n_day + 1}
        if over:
            fail.append(KISError("CAP", "하루 주문 수 한도"))
            self.alert_once("maxorders", "⚠ 하루 주문 수 한도에 닿아 오늘 남은 주문을 내지 않습니다.")
            return None
        est = qty * (price or self.kis.price(code)["prpr"]) if side == "buy" and cap_value is not None else 0
        if side == "buy" and cap_value is not None and est > cap_value * 1.001:
            fail.append(KISError("CAP", "금액 한도 초과"))
            self.alert_once(f"cap{code}", f"⚠ {code} 매수 금액 {est:,.0f}원이 한도 {cap_value:,.0f}원을 넘어 주문하지 않았습니다.")
            return None
        rec = {"key": key, "job": job, "code": code, "side": side, "qty": int(qty), "price": price, "market": market, "why": why, **(meta or {})}
        if self.dry:
            self.S.log(f"[시험] 주문 안 냄: {rec}")
            return {"odno": "DRY", "orgno": ""}
        try:
            self.S.journal(dict(rec, stage="intent"))
        except OSError as e:
            if side == "buy":                                         # 기록을 못 남기면 중복을 막을 수 없으니 사지 않음. 매도는 계속
                fail.append(KISError("DISK", "기록을 남길 수 없음"))
                self.alert_once("disk", f"⚠ 서버 디스크에 기록을 남길 수 없어 매수하지 않습니다({e.strerror}). 손절·매도는 계속합니다.")
                return None
        try:
            r = self.kis.order(code, side, int(qty), price, market)
        except KISError as e:
            fail.append(e)
            if e.code == "NET":                                       # 응답이 끊김 → 접수됐을 수 있으니 다시 보내지 않고 주문 목록에서 확인
                seen = False                                          # 혼잡하면 주문 목록에 늦게 뜸 → 약 30초 동안 찾음(못 찾아도 다음 시도 때 먼저 다시 찾음)
                for _ in range(10):
                    time.sleep(3)
                    try:
                        got = self.find_sent(key, code, side, qty)
                        seen = True
                    except KISError:
                        continue
                    if got:
                        fail.clear()
                        return got
                if not seen:                                          # 조회도 안 됨 → '보내는 중'으로 남겨 다음 시도 때 먼저 찾아봄
                    self.S.log(f"주문 접수 확인 못 함 {side} {code}: {e}")
                    return None
                self._note(dict(rec, ok=False, err=str(e), unsure=True))  # 목록에 아직 없음 → 다음 시도 때 다시 보내기 전에 먼저 찾아봄
                self.S.log(f"주문 접수 확인 못 함 {side} {code}: {e} — 약 30초 동안 목록에 없어 안 들어간 것으로 봄(다시 내기 전에 한 번 더 찾음)")
                return None
            self._note(dict(rec, ok=False, err=str(e)))
            self.S.log(f"주문 실패 {side} {code}: {e}")
            if not transient(e):                                      # 잠깐의 장애는 부른 쪽이 다시 시도하고, 끝내 안 되면 거기서 알림
                self.alert_once(f"fail{job}{code}{side}", f"⚠ 주문 실패: {'매수' if side == 'buy' else '매도'} {self.name(None, code)} {qty}주 — {e.msg or e.code}")
            return None
        self._note(dict(rec, ok=True, odno=r["odno"], orgno=r["orgno"]))
        self.S.save()
        self.S.log(f"주문 {side} {code} {qty}주 {'시장가' if market else f'{price:,.0f}'} ({why}) → {r['odno']}")
        return r

    def recheck_unsure_buy(self, key: str, code: str, qty: int, meta: dict, fail: list) -> dict | None:
        """접수 여부를 끝내 확인 못 한 매수를 다시 내기 직전: 주문 목록을 몇 초 더 찾고, 그래도 없으면 잔고를 봄.
        돌려주는 값: 찾은 주문(dict) · {} = 이미 잔고에 들어와 있음(다시 내지 않음) · None = 정말 안 들어간 것으로 보고 다시 냄."""
        for _ in range(UNSURE_POLLS):
            time.sleep(3)
            try:
                got = self.find_sent(key, code, "buy", qty)
            except KISError:
                continue
            if got:
                return got
        if not meta.get("stop"):                                     # ETF 매수(이미 보유 중일 수 있음)는 잔고로 판단할 수 없음
            return None
        try:
            h = self.kis.balance()["holdings"].get(code)
        except KISError as e:                                        # 잔고도 못 봄 → 다시 내면 두 번 살 수 있으니 이번엔 내지 않음(다음 시도 때 다시 확인)
            fail.append(e)
            return {}
        if not h or h.get("qty", 0) <= 0:
            return None
        with self.S.lock:                                            # 주문 목록엔 아직 없지만 잔고에 들어옴 → 앞 주문이 체결된 것. 바로 손절 감시에 넣음
            if code not in self.S.st["owned"] and code not in self.S.st["pending"]:
                self.S.st["owned"][code] = {"qty": int(h["qty"]), "stop": meta["stop"], "since": str(today()), "name": meta.get("name", code),
                                            "from_bal": True}
        self._note({"key": key, "job": key.split("|")[0], "code": code, "side": "buy", "why": key.split("|", 3)[-1], "qty": int(h["qty"]),
                    "ok": True, "odno": "", "recovered": True, "from_bal": True})
        self.S.save()
        self.S.log(f"끊겼던 매수가 주문 목록엔 없지만 잔고에 {h['qty']}주 → 다시 내지 않고 손절 감시에 넣음: {key}")
        self.tell(f"🔎 응답이 끊겼던 매수가 잔고에 들어와 있어 다시 주문하지 않았습니다: {meta.get('name', code)} {h['qty']}주(손절 감시 중)")
        fail.append(KISError("DUP", "이미 잔고에 있음"))
        return {}

    def _note(self, rec: dict) -> None:
        try:
            self.S.journal(rec)
        except OSError as e:
            self.S.log(f"주문 기록 실패: {e!r} {rec.get('key')}")

    def name(self, plan: dict | None, code: str) -> str:
        if code in ETF_NAME:
            return ETF_NAME[code]
        if plan:
            for s, n in (plan.get("names") or {}).items():
                if s.split(".")[0] == code:
                    return n
        o = self.S.st["owned"].get(code) or self.S.st["pending"].get(code) or {}
        return o.get("name", code)

    def sync_owned(self, H: dict) -> bool:
        """자동매매 보유 목록을 실제 잔고에 맞춤(팔린 만큼 줄이고, 다 팔리면 지움).
        잔고 응답이 한 번 비거나 방금 체결이 늦게 반영돼도 손절 감시가 풀리지 않게, 20초 넘게 3번 이상 이어서 같을 때만 반영.
        돌려주는 값: 아직 확인 중인 차이가 있으면 True."""
        ch = False
        with self.S.lock:
            owned = self.S.st["owned"]
            for code in list(owned):
                q = max(H.get(code, {}).get("qty", 0), 0)
                if q >= owned[code]["qty"]:
                    self._shrink.pop(code, None)
                    continue
                q0, n, t0 = self._shrink.get(code, (q, 0, time.time()))
                if q0 != q:
                    n, t0 = 0, time.time()
                self._shrink[code] = (q, n + 1, t0)
                if n + 1 < 3 or time.time() - t0 < 20:
                    continue
                del self._shrink[code]
                if q <= 0:
                    del owned[code]
                else:
                    owned[code]["qty"] = q
                ch = True
            for code in [c for c in self._shrink if c not in owned]:
                del self._shrink[code]
            wait = bool(self._shrink)
        if ch:
            self.S.save()
        return wait

    def buy_toward(self, job: str, acct: dict, tgt: dict, budget: float, B: dict, tag: str) -> list[str]:
        """현금 budget을 목표에 모자란 ETF에 모자란 만큼 비례해 나눠 사기(매도 없음)."""
        H = acct["holdings"]
        gap = {c: t - (H[c]["value"] if c in H else 0.0) for c, t in tgt.items()}
        need = {c: v for c, v in gap.items() if v > 0}
        tot = sum(need.values())
        out = []
        if tot <= 0 or budget <= 0:
            return out
        for c, v in sorted(need.items(), key=lambda x: -x[1]):
            amt = min(v, budget * v / tot)
            px = self.kis.price(c)["prpr"]
            if px <= 0:
                continue
            lim = ceil_tick(px + tick_etf(px), etf=True)
            q = min(int(amt // lim), int(B["total"] * MAX_ETF_PCT // lim))     # 한도를 넘으면 한도까지만
            if q > 0 and self.send(job, c, "buy", q, lim, why=tag, cap_value=B["total"] * MAX_ETF_PCT):
                out.append(f"{ETF_NAME.get(c, c)} +{q * lim / 1e4:,.0f}만")
        return out

    # ─────────────────────────────── 작업 ───────────────────────────────
    def mark_book(self, plan: dict, d: dt.date) -> tuple[list[tuple[str, str]], KISError | None]:
        """모델 장부대로 손절가를 맞추고, 팔아야 할 종목을 '꼭 팔 목록'에 적음. 여기 적히면 손절 감시가 팔릴 때까지 계속 팖.
        돌려주는 값: 팔 종목, 손절가를 못 맞춘 종목이 있으면 그 오류(부른 쪽이 할 일을 다 한 뒤 다시 시도)."""
        owned, pos, out, bad = self.S.st["owned"], {p["sym"].split(".")[0]: p for p in plan["positions"]}, [], None
        for code in list(owned):
            p = pos.get(code)
            if p is None and owned[code].get("since", "") >= str(d):
                continue                                   # 오늘 산 종목은 어제 계획에 없는 게 정상
            why = "모델 장부에 없음" if p is None else p["exit"]
            if why:
                with self.S.lock:
                    self.S.st["must_sell"].setdefault(code, {"why": str(why), "day": str(d)})
                out.append((code, str(why)))
                continue
            try:                                           # 손절가: 매일 모델 장부 값 × 가격 기준 비율
                r, _ = self.basis(code, p.get("close") or 0)
                with self.S.lock:
                    owned[code]["stop"] = float(floor_tick(p["stop"] * r))
            except KISError as e:                          # 한 종목의 조회 오류가 다른 종목을 막지 않게
                bad = e
        self.S.save()
        return out, bad

    def job_catchup(self) -> None:
        """장전 작업이 끝나지 못한 날(서버 꺼짐·증권사 장애): 개장 뒤에라도 손절가와 팔 종목을 장부대로 맞춤."""
        if self.S.job("preopen")["status"] == "done":
            return
        plan = self.plan_for(today())
        if plan is None:
            self.alert_once("noplan", "⚠ 오늘 쓸 주문 계획(전 거래일 종가 기준)이 없습니다 → 신규 매수는 쉬고, 보유 종목 손절 감시만 합니다.")
            return
        out, bad = self.mark_book(plan, today())
        if bad is not None:
            raise bad
        self.tell("↺ 장전 작업을 제때 못 해 개장 뒤에 맞췄습니다" + (": " + ", ".join(f"{self.name(plan, c)} 매도({w})" for c, w in out) if out else "(팔 종목 없음)."))

    def job_preopen(self) -> None:
        d = today()
        if now_kst() >= self.session(d)[0]:                 # 개장 뒤에는 장전 작업을 하지 않음(오늘 산 종목을 '장부에 없음'으로 팔지 않게)
            return
        plan = self.plan_for(d)
        if plan is None:
            self.alert_once("noplan", "⚠ 오늘 쓸 주문 계획(전 거래일 종가 기준)이 없습니다 → 신규 매수는 쉬고, 보유 종목 손절 감시만 합니다.")
            return
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        H = acct["holdings"]
        self.sync_owned(H)
        owned = self.S.st["owned"]
        proceeds = 0.0
        out, bad = self.mark_book(plan, d)
        for code, why in out:
            h = H.get(code)
            q = min(owned[code]["qty"], h["sellable"]) if h else 0
            fail: list = []
            if q > 0 and self.send("preopen", code, "sell", q, market=True, why=why, fail=fail):
                proceeds += q * h["price"]
                self.tell(f"📤 시가 매도 주문: {self.name(plan, code)} {q}주 ({why})")
            elif fail and transient(fail[-1]):
                bad = fail[-1]                                 # 통신 장애로 못 냄 → 작업을 다시(개장 뒤에도 남으면 손절 감시가 팖)
        if plan["orders"] and not self.S.st["halt"]:
            self.fund_buys(plan, w, B, H, proceeds)
        if bad is not None:
            raise bad                                          # 손절가를 못 맞춘 종목이 있음 → 다시(이미 낸 주문은 기록으로 막힘)

    def fund_buys(self, plan: dict, w: dict, B: dict, H: dict, proceeds: float) -> None:
        """장전: 오늘 매수할 돈이 모자라면 쉬는 돈 ETF를 동시호가에 팖."""
        owned = self.S.st["owned"]
        if any(r.get("job") == "buys" and r.get("ok") for r in self.S.today_journal()):
            return                                         # 오늘 매수가 이미 나갔으면 자금 마련도 끝난 것
        held = set(H) | set(owned) | set(self.S.st["pending"])
        need = sum(B["kr"] * o["w"] / 100 for o in plan["orders"] if o["sym"].split(".")[0] not in held)
        short = need * 1.01 - self.kis.buyable() - proceeds * 0.995
        if short <= 0:
            return
        idle = ETF[plan.get("kr_idle", "BOND")]
        h = H.get(idle)
        if not h:
            self.S.log(f"매수 자금 부족 {short:,.0f}원, 쉬는 돈 ETF 보유 없음 → 매수 크기를 현금에 맞춤")
            return
        fixed = sum(B["total"] * v for k, v in w.items() if k != "KR" and ETF.get(k) == idle)     # 고정 몫과 같은 ETF면 그만큼은 남김
        q = min(h["sellable"], math.ceil(min(short, max(h["value"] - fixed, 0.0)) / h["price"])) if h["price"] > 0 else 0
        if q > 0:
            self.send("preopen", idle, "sell", q, market=True, why="매수 자금")

    def market_opened(self) -> bool:
        """정규장 시가가 잡혔는지: 시가와 오늘 누적 거래량이 모두 있어야 함(장 전 값·전날 값에 속지 않게)."""
        p = self.kis.price(PROBE)
        return p["oprc"] > 0 and p.get("vol", 1) > 0

    def job_buys(self) -> None:
        d = today()
        o_t, _ = self.session(d)
        opened = False
        while True:                                                # 시가가 잡힐 때까지(개장 5분 뒤까지)
            if self.market_opened():
                opened = True
                break
            if now_kst() >= o_t + dt.timedelta(minutes=5):
                break
            time.sleep(10)
        if not opened:
            if self.S.st["session"].get(str(d)):                    # 이미 1시간 미룬 뒤에도 안 열림 → 휴장
                self.mark_closed(d, "늦은 개장 시각에도 시가 없음")
            else:
                self.delay_session(d, f"{o_t:%H:%M} 뒤 5분 동안 시가 없음")
            return
        plan = self.plan_for(d)
        if plan is None or self.S.st["halt"] or not plan["orders"]:
            return
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        backups = list(plan.get("backups") or [])
        self.adopt_orphans()                                       # 앞서 보내다 끊긴 매수부터 찾아 둠
        until = o_t + dt.timedelta(minutes=4, seconds=45)
        sent = {r["code"] for r in self.S.today_journal() if r.get("job") == "buys" and r.get("side") == "buy" and r.get("ok")}     # 오늘 이미 산(팔았어도) 종목
        todo = [(o, 0) for o in plan["orders"]]
        bought = []
        while todo:
            o, tries = todo.pop(0)
            code = o["sym"].split(".")[0]
            if code in acct["holdings"] or code in self.S.st["owned"] or code in self.S.st["pending"] or code in sent:
                continue
            try:
                r, px = self.basis(code, o.get("close") or 0)
            except KISError as e:
                if transient(e) and now_kst() < until:
                    todo.append((o, tries))                        # 조회 장애 → 다른 종목 먼저 하고 다시
                    time.sleep(2)
                else:
                    self.tell(f"⚠ 매수 못 함: {self.name(plan, code)} — 시세 조회 실패({e.msg or e.code})")
                continue
            lim, stp = floor_tick(o["limit"] * r), floor_tick(o["stop"] * r)
            op = px["oprc"] if px.get("vol", 1) > 0 else 0.0         # 오늘 거래가 없으면 아직 시가 없음(VI·거래 정지)
            if op <= 0 and tries < 9 and now_kst() < o_t + dt.timedelta(minutes=4):
                todo.append((o, tries + 1))                        # VI 등으로 이 종목만 시가가 늦음 → 뒤로 미뤄 다시
                if all(t > 0 for _, t in todo):
                    time.sleep(20)
                continue
            skip = None
            if abs(r - 1) > 0.02:                          # 신호 뒤 분할·권리락 → 신호 자체를 믿기 어려움(모델도 다음 날 다시 판단)
                skip = f"신호일 뒤 가격 기준 변경(×{r:.3f})"
            elif op <= 0:
                skip = "시가 없음(거래 정지?)"
            elif op > lim:
                skip = f"시가 {op:,.0f} > 지정가 {lim:,}"
            elif op <= stp:
                skip = f"시가 {op:,.0f} ≤ 손절가 {stp:,}"
            if skip:
                self.tell(f"↪ 매수 건너뜀: {self.name(plan, code)} — {skip}")
                if backups:                                # 모델과 같음: 시가 조건으로 빠진 수만큼 예비 종목을 순서대로
                    todo.append((backups.pop(0), 0))
                continue
            self.ensure_cash(B["kr"] * o["w"] / 100 * 1.006, plan, w, B, until - dt.timedelta(minutes=1))
            res, qty, msg = self.buy_sure(code, lim, stp, B["kr"] * o["w"] / 100, B["total"] * MAX_STOCK_PCT, f"돌파 {o['g']}", self.name(plan, code), until)
            if res:
                bought.append(f"{self.name(plan, code)} {qty}주 @{lim:,}(손절 {stp:,})")
                self.book(code, res, stp, self.name(plan, code))
            elif msg:
                self.tell(f"⚠ 매수 못 함: {self.name(plan, code)} — {msg}")
        if bought:
            self.tell("📥 매수 주문(지정가, 6분 뒤 미체결 취소):\n  " + "\n  ".join(bought))

    def ensure_cash(self, need: float, plan: dict, w: dict, B: dict, until: dt.datetime) -> None:
        """매수할 돈이 들어올 때까지 확인. 장전 ETF 매도가 안 나갔거나 모자라면 지금 쉬는 돈 ETF를 팔아 마련."""
        n = sum(1 for r in self.S.today_journal() if r.get("ok") and str(r.get("why", "")).startswith("매수 자금 보충"))
        n0 = n
        while need > 0:
            try:
                cash = self.kis.buyable() * 0.995
                if cash >= need:
                    return
                fills = self.kis.fills(today())
                if not any(f["side"] == "sell" and f["left"] > 0 and not f["orig"] for f in fills):     # 팔리는 중인 게 없음 → 더 팔아야 함
                    idle = ETF[plan.get("kr_idle", "BOND")]
                    h = self.account()["holdings"].get(idle)
                    fixed = sum(B["total"] * v for k, v in w.items() if k != "KR" and ETF.get(k) == idle)
                    q = min(h["sellable"], math.ceil(min((need - cash) * 1.01, max(h["value"] - fixed, 0.0)) / h["price"])) if h and h["price"] > 0 else 0
                    if q <= 0 or n - n0 >= 3:
                        self.S.log(f"매수 자금 {cash:,.0f}원 < 필요 {need:,.0f}원, 더 팔 쉬는 돈 없음 → 있는 돈에 맞춤")
                        return
                    n += 1
                    self.send("buys", idle, "sell", q, market=True, why=f"매수 자금 보충{n}")
            except KISError as e:
                self.S.log(f"매수 자금 확인 실패: {e}")
            if now_kst() >= until:
                return
            time.sleep(3)

    def buy_sure(self, code: str, lim: int, stp: int, val: float, cap: float, why: str, name: str, until: dt.datetime) -> tuple[dict | None, int, str]:
        """매수 하나를 될 때까지(개장 5분 안). 통신 장애는 접수 여부를 확인하고 다시, 돈이 모자란다고 거절되면 1%씩 줄여 다시."""
        less, msg = 1.0, ""
        while True:
            fail: list = []
            try:
                cash = self.kis.buyable(code, lim)
                qty = int(min(val, cash * 0.995) * less // lim)
                if qty < 1:
                    return None, 0, f"살 돈 부족(필요 {val:,.0f}원, 가능 {cash:,.0f}원)"
                res = self.send("buys", code, "buy", qty, lim, why=why, cap_value=cap, meta={"stop": stp, "name": name}, fail=fail)
                e = fail[-1] if fail else None
            except KISError as x:
                res, e, qty = None, x, 0
            if res:
                return res, qty, ""
            if e is None or e.code in ("CAP", "DUP", "DISK"):
                if e is not None and e.code == "DUP":
                    self.adopt_orphans()
                return None, 0, ""
            msg = e.msg or e.code
            if "금액" in msg and not transient(e):
                less *= 0.99
                if less < 0.9:
                    return None, 0, msg
            elif not transient(e):
                return None, 0, f"증권사 거절: {msg}"
            if now_kst() >= until:
                return None, 0, f"개장 5분 안에 주문이 들어가지 않음({msg})"
            time.sleep(2)

    def book(self, code: str, res: dict, stop: float, name: str) -> None:
        """나간 매수를 추적 목록에(여기서부터 손절 감시 대상)."""
        d = str(today())
        with self.S.lock:
            self.S.st["pending"][code] = {"stop": stop, "name": name, "odno": res["odno"], "orgno": res["orgno"], "rec": 0, "day": d}
            self.S.st["booked"] = {d: self.S.st["booked"].get(d, []) + [res["odno"]]}
        self.S.save()

    def adopt_orphans(self) -> None:
        """증권사에는 있는데 추적 목록에 없는 우리 매수(응답이 늦게 나타났거나 기록 전에 꺼짐)를 찾아 손절 감시에 넣음. 겹친 주문은 취소."""
        if self.dry:
            return
        want: dict[str, dict] = {}
        for r in self.S.today_journal():
            if r.get("job") == "buys" and r.get("side") == "buy" and r.get("stage") == "intent" and r.get("stop"):
                want.setdefault(r["code"], {"stop": r["stop"], "name": r.get("name", r["code"]), "qty": set()})["qty"].add(int(r["qty"]))
        if not want:
            return
        d = str(today())
        for f in self.kis.fills(today()):
            m = want.get(f["code"])
            if m is None or f["side"] != "buy" or f["orig"] or f["qty"] not in m["qty"] or f["odno"] in self.S.st["booked"].get(d, []):
                continue
            ob = self.S.st["owned"].get(f["code"])
            if ob and ob.get("from_bal") and f["code"] not in self.S.st["pending"]:
                with self.S.lock:                                  # 잔고로 먼저 넣어 둔 매수의 주문이 이제 목록에 보임 → 겹친 주문이 아니라 그 주문
                    ob.pop("from_bal", None)
                    ob["qty"] = max(int(ob["qty"]), int(f["filled"]))
                    self.S.st["booked"] = {d: self.S.st["booked"].get(d, []) + [f["odno"]]}
                    if f["left"] > 0:                              # 남은 수량은 보통 매수처럼 정리(6분 뒤 취소·체결분 기록)
                        self.S.st["pending"][f["code"]] = {"stop": m["stop"], "name": m["name"], "odno": f["odno"], "orgno": f["orgno"],
                                                           "rec": int(f["filled"]), "day": d}
                self.S.save()
                continue
            if f["code"] not in self.S.st["pending"] and f["code"] not in self.S.st["owned"]:
                self.book(f["code"], f, m["stop"], m["name"])
                self.tell(f"🔎 응답이 끊겼던 매수를 찾아 손절 감시에 넣었습니다: {m['name']} {f['qty']}주")
                continue
            if f["left"] > 0:                                      # 이미 같은 종목 주문이 있음 → 겹친 것은 취소
                try:
                    self.kis.cancel(f["odno"], f["orgno"])
                except KISError as e:                              # 취소가 거절·끊김(그사이 다 체결, 느린 응답 뒤 다시 보낸 취소 등) → 작업을 멈추지 않고 다시 읽어 판단
                    self.S.log(f"겹친 매수 취소 실패 {f['code']}: {e}")
                time.sleep(2)
                f = next((x for x in self.kis.fills(today()) if x["odno"] == f["odno"]), f)
                if f["left"] > 0:                                  # 아직 살아 있는 주문 → 정리됐다고 적지 않고 다음 확인 때 다시 취소
                    self.S.log(f"겹친 매수 {f['code']} 남은 {f['left']}주 취소 확인 안 됨 → 다음 확인 때 다시")
                    continue
            with self.S.lock:
                if f["filled"] > 0:
                    o = self.S.st["owned"].setdefault(f["code"], {"qty": 0, "stop": m["stop"], "since": d, "name": m["name"]})
                    o["qty"] += f["filled"]
                self.S.st["booked"] = {d: self.S.st["booked"].get(d, []) + [f["odno"]]}
            self.S.save()
            self.tell(f"⚠ 겹친 매수 주문을 정리했습니다: {m['name']} (취소, 이미 체결된 {f['filled']}주는 손절 감시에 포함)")

    def settle_pending(self, cancel: bool) -> None:
        """매수 주문 정리: (cancel이면) 남은 수량 취소 → 체결분을 자동매매 보유 목록에 기록. 주문이 끝날 때까지 목록에 남겨 둠."""
        self.adopt_orphans()
        pend = self.S.st["pending"]
        if not pend:
            return
        d = today()
        fills = {f["odno"]: f for f in self.kis.fills(d)}
        if cancel and not self.dry:
            for code, p in list(pend.items()):
                f = fills.get(p["odno"])
                if f and f["left"] > 0:
                    try:
                        self.kis.cancel(p["odno"], p.get("orgno") or f.get("orgno", ""))
                        self.S.log(f"미체결 취소 {code} {f['left']}주")
                    except KISError as e:
                        self.S.log(f"취소 실패 {code}: {e}")
            time.sleep(2)
            fills = {f["odno"]: f for f in self.kis.fills(d)}
        msg = []
        with self.S.lock:
            for code, p in list(pend.items()):
                f = fills.get(p["odno"])
                if f is None:
                    if p.get("day") != str(d) or self.dry:
                        del pend[code]                      # 지난 날 주문(이미 만료)·시험 주문
                    continue
                q_new = f["filled"] - p.get("rec", 0)
                if q_new > 0:
                    o = self.S.st["owned"].setdefault(code, {"qty": 0, "stop": p["stop"], "since": str(d), "name": p["name"]})
                    o["qty"] += q_new
                    o["stop"] = p["stop"]
                    p["rec"] = f["filled"]
                    msg.append(f"{p['name']} {q_new}주 @{f['avg']:,.0f}")
                if f["left"] <= 0:
                    del pend[code]
        self.S.save()
        if msg:
            self.tell("✅ 매수 체결: " + ", ".join(msg))
        if cancel and pend:
            raise RuntimeError(f"미체결 매수 {len(pend)}건 취소 확인 안 됨 — 다시 시도")

    def job_cancel(self) -> None:
        self.settle_pending(cancel=True)

    def job_sweep(self, tag: str = "남은 현금") -> None:
        """남은 현금 → 목표 비중에 모자란 ETF부터(입금도 이렇게 반영). 리밸런싱하는 날은 리밸런싱이 끝난 뒤에만.
        장중 10분마다도 불림(topup): 덜 체결된 ETF 매수는 취소하고 지금 가격·지금 모자란 만큼 다시 → 멈춤·재시작·부분 체결 뒤에도 목표 비중으로 수렴."""
        d = today()
        if self.S.st["halt"]:
            return
        if self.rebalance_day(d) and self.S.job("rebalance")["status"] != "done":
            return
        self.cancel_etf_buys()
        plan = self.plan_for(d)
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        reserve = self.us_reserve(acct, w)
        if reserve > 0:
            cash = self.kis.buyable()
            if cash < reserve:                                 # 오늘 밤 MSTR 살 돈: 단기채를 팔아 원화로
                c = ETF["BOND"]
                h = acct["holdings"].get(c, {})
                px = self.kis.price(c)["prpr"]
                q = min(int((reserve - cash) // px) + 1, h.get("sellable", 0)) if px > 0 else 0
                if q > 0 and self.send("sweep_us", c, "sell", q, floor_tick(px - tick_etf(px), etf=True), why="오늘 밤 MSTR 매수 대금"):
                    self.S.log(f"MSTR 매수 대금 마련: 단기채 {q}주 매도")
        excess = self.kis.buyable() - max(100_000, B["total"] * 0.003) - reserve
        if excess < max(300_000, B["total"] * 0.005):
            return
        tgt = self.targets(acct, w, self.idle_key(plan))
        done = self.buy_toward("sweep" if now_kst().hour < 12 else "sweep_pm", acct, tgt, excess, B, f"{tag} {now_kst():%H:%M}")
        if done:
            self.S.log("남은 현금 배분: " + ", ".join(done))

    def update_note(self) -> None:
        """윈도우 자동 업데이트(deploy/windows/update.ps1)가 남긴 쪽지를 텔레그램으로 알리고 지움."""
        f = HOME / "data" / "update_note.json"
        if not f.exists():
            return
        try:
            n = json.loads(read_text(f).lstrip("\ufeff"))
            f.unlink()
        except (ValueError, OSError):
            return
        v = str(n.get("version", ""))[:7]
        if n.get("kind") == "ok":
            self.tell(f"🔄 프로그램 자동 업데이트 완료(버전 {v}) · 설정·기록은 그대로")
        elif n.get("kind") == "rollback":
            self.tell(f"⚠ 새 버전({v})이 제대로 켜지지 않아 이전 버전으로 되돌렸습니다. 매매는 이전 버전으로 계속합니다.")
        else:
            self.alert_once(f"upd_fail{v}", f"⚠ 자동 업데이트를 못 했습니다({str(n.get('msg', ''))[:120]}). 지금 버전으로 계속 돌고, 다음 업데이트 때 다시 시도합니다.")

    # ───── 미국 장(밤): MSTR 몫 맞추기 ─────
    @staticmethod
    def et_now() -> dt.datetime:
        global ET
        if ET is None:
            from zoneinfo import ZoneInfo
            ET = ZoneInfo("America/New_York")
        return now_kst().astimezone(ET)

    def us_open_day(self, d: dt.date) -> bool:
        if d.weekday() >= 5:
            return False
        try:
            import holidays  # type: ignore
            return d not in holidays.NYSE(years=d.year)
        except Exception as e:  # noqa: BLE001  — 라이브러리가 없거나 고장: 전엔 모든 평일을 장날로 봐 성탄절 등에도 주문을 내려 했음
            if not getattr(self, "_nyse_warned", False):
                self._nyse_warned = True
                self.S.log(f"미국 휴장일 라이브러리 오류({e!r}) → 정기 휴장일 규칙으로 대신")
            return d not in nyse_closed(d.year)

    @staticmethod
    def us_half_day(d: dt.date) -> bool:
        """미국 장이 13:00(현지)에 일찍 끝나는 날: 추수감사절 다음 날 · 12/24 · 7/3 (그날이 휴장이면 us_open_day가 먼저 거름)."""
        return (d.month, d.day) in ((7, 3), (12, 24)) or (d.month == 11 and d.weekday() == 4 and 23 <= d.day <= 29)

    def us_due(self) -> dt.date | None:
        """미국 정규장 10:00~15:30(현지, 일찍 끝나는 날은 12:30까지) 사이이고 오늘 밤 작업이 아직이면 미국 날짜.
        멈춤 중에도 돎: 규칙 매도(200일선 아래 → 전량 매도)는 국내 손절처럼 계속하고, 매수·비율 맞춤만 쉼(_job_us에서)."""
        if "MSTR" not in W:
            return None
        e = self.et_now()
        end = dt.time(12, 30) if self.us_half_day(e.date()) else dt.time(15, 30)     # 장이 끝난 뒤 내면 거절되거나 시간외로 들어감
        if not self.us_open_day(e.date()) or not (dt.time(10, 0) <= e.time() < end):
            return None
        j = self.S.st.setdefault("us_jobs", {}).get(str(e.date()), {})
        if j.get("status") == "done" or (j.get("n", 0) >= 4) or time.time() - j.get("t", 0) < 600:
            return None
        return e.date()

    def job_us(self, ud: dt.date) -> None:
        """MSTR 몫 = 총자산 × 15% × f. 몫 안 비율이 목표와 10%p 넘게 다르거나 신호가 꺼졌으면 지정가로 맞춤(최대 3번 다시 냄)."""
        js = self.S.st.setdefault("us_jobs", {})
        j = js.setdefault(str(ud), {"status": "", "n": 0, "t": 0.0})
        for k in sorted(js)[:-15]:
            del js[k]
        j["n"] += 1
        j["t"] = time.time()
        self.S.save()
        m = self.us_plan()
        if not m:
            self.alert_once("us_noplan", "⚠ MSTR 판단이 없어(계획 계산 실패) 오늘 밤 MSTR 몫은 그대로 둡니다.")
            j["status"] = "done"
            return
        if (ud - dt.date.fromisoformat(m["asof"])).days > 5:
            self.alert_once(f"us_stale{ud}", f"⚠ MSTR 판단이 오래됨({m['asof']} 종가) → 오늘 밤은 그대로 둡니다.")
            j["status"] = "done"
            return
        w = W
        self._us_force = True                                 # 밤 작업은 늘 새로 조회
        try:
            self._job_us(ud, j, m, w)
        finally:
            self._us_force = False
            with self.S.lock:                                 # 사고판 뒤에는 다음 조회 때 새로 읽음
                if self.S.st.get("us_last"):
                    self.S.st["us_last"]["t"] = 0

    def _job_us(self, ud: dt.date, j: dict, m: dict, w: dict) -> None:
        for x in self.kis.us_fills(ud):                        # 다시 시작했을 때 남아 있던 MSTR 주문은 먼저 취소(두 번 사지 않게)
            if x["code"] == US_SYM and x["left"] > 0 and not self.dry:
                try:
                    self.kis.us_cancel(US_SYM, x["odno"], x["left"])
                    time.sleep(5)
                except KISError as e:
                    self.S.log(f"남은 MSTR 주문 취소 실패: {e}")
        acct = self.account()
        us = acct["us"]
        if not us.get("ok"):
            raise KISError("US", "미국 잔고 조회 실패", "us_bal")
        sleeve = acct["managed"] * w["MSTR"]
        cur = us["value"] / sleeve if sleeve > 0 else 0.0
        f = float(m["f"])
        off = f <= 0 and us["qty"] > 0
        if not off and abs(f - cur) <= m.get("band", 0.10):
            self.S.log(f"MSTR 몫: 목표 {f * 100:.0f}% · 지금 {cur * 100:.0f}% → 차이 작아 그대로")
            j["status"] = "done"
            return
        if self.S.st["halt"] and not off:                     # 멈춤: 신규 매수·비율 맞춤은 쉬고, 규칙 매도(전량)만 함
            self.S.log(f"MSTR 몫: 멈춤 중이라 비율 맞춤(목표 {f * 100:.0f}% · 지금 {cur * 100:.0f}%)은 쉼")
            j["status"] = "done"
            return
        px = self.kis.us_price(US_SYM)["last"]
        rate = us.get("rate") or (m["krw"] / m["close_usd"] if m.get("close_usd") else 0)
        if px <= 0 or rate <= 0:
            raise KISError("US", "MSTR 가격·환율 없음", "us_price")
        side = "sell" if (off or f < cur) else "buy"
        want_usd = (us["qty"] if off else abs(f - cur) * sleeve / rate / px)
        qty = int(us["sellable"] if off else (min(math.ceil(want_usd), us["sellable"]) if side == "sell" else int(want_usd)))
        done_q, spent = 0, 0.0
        stuck = ""                                               # 주문 상태를 확인할 수 없으면 그 밤은 더 내지 않음(두 번 사지 않게)
        for rnd in range(3):
            left = qty - done_q
            if left <= 0:
                break
            slip = (0.005, 0.01, 0.02)[rnd]
            lim = round(px * (1 + slip), 2) if side == "buy" else round(px * (1 - slip), 2)
            if side == "buy":
                left = min(left, self.kis.us_buyable(US_SYM, lim))
                if left <= 0:
                    self.alert_once(f"us_cash{ud}", "ℹ 모의투자에서는 원화로 미국 주식 사기(통합증거금)가 안 돼 MSTR은 건너뜁니다. 실전에서 통합증거금 신청 뒤 삽니다."
                                    if self.env == "paper" else "⚠ MSTR 살 돈이 부족합니다(통합증거금 신청 여부·원화 예수금 확인). 오늘 밤은 건너뜁니다.")
                    break
            key = f"us|{ud}|{side}|{j['n']}|{rnd}"
            self.S.journal({"key": key, "stage": "intent", "code": US_SYM, "side": side, "qty": left, "price": lim})
            if self.dry:
                break
            r = self.kis.us_order(US_SYM, side, left, lim)
            self.S.journal({"key": key, "stage": "sent", "code": US_SYM, "side": side, "qty": left, "price": lim, "odno": r["odno"]})
            time.sleep(90)
            fl = [x for x in self.kis.us_fills(ud) if x["odno"] == r["odno"]]
            if not fl:
                # 방금 낸 주문이 주문 목록에 안 보임 → 체결·미체결을 알 수 없음. 미국 지정가 주문은 그날 장 끝에 사라지고,
                # 다음 밤에 실제 잔고로 다시 계산하므로 오늘 밤은 여기서 멈춤.
                stuck = f"주문({r['odno']})을 주문 목록에서 확인하지 못함"
                break
            o = fl[0]
            if o["left"] > 0:
                try:
                    self.kis.us_cancel(US_SYM, r["odno"], o["left"])
                except KISError as e:
                    self.S.log(f"MSTR 미체결 취소 실패: {e}")
                time.sleep(10)
                # 취소 뒤 다시 읽은 값으로 체결 수량을 셈: 읽은 뒤 취소가 닿기 전에 더 체결된 몫을 빼먹으면 다음 회차가 그만큼 더 삼(매도면 가진 것보다 더 팔려다 거절)
                fl2 = [x for x in self.kis.us_fills(ud) if x["odno"] == r["odno"]]
                if fl2:
                    o = fl2[0]
                if not fl2 or o["left"] > 0:                     # 취소가 확인 안 됨 → 남은 주문이 살아 있을 수 있으니 더 내면 두 번 삼
                    stuck = (f"미체결 주문({r['odno']}) 취소가 확인되지 않음({o['left']}주 남음)" if fl2 else
                             f"미체결 주문({r['odno']}) 취소 뒤 주문 목록에서 확인하지 못함")
            got = o["filled"]
            done_q += got
            spent += got * (o["avg"] if o["avg"] else lim)
            if stuck:
                break
            px = self.kis.us_price(US_SYM)["last"] or px
        j["status"] = "done"
        why = "200일선 아래 → 전부 매도" if off else f"몫 안 비율 {cur * 100:.0f}% → 목표 {f * 100:.0f}%"
        self.tell(f"🇺🇸 MSTR {'매수' if side == 'buy' else '매도'} {done_q}/{qty}주 (평균 ${spent / done_q:,.2f})" if done_q else
                  f"🇺🇸 MSTR {'매수' if side == 'buy' else '매도'} 주문 {qty}주 → 체결 없음(다음 밤 다시)")
        self.S.log(f"MSTR {side} {done_q}/{qty}주 · {why}" + (f" · {stuck} → 오늘 밤은 더 내지 않음" if stuck else ""))
        if stuck:
            self.alert_once(f"us_stuck{ud}", f"⚠ MSTR {stuck} → 오늘 밤은 더 주문하지 않습니다. 다음 밤 실제 잔고로 다시 맞춥니다.")
        elif done_q < qty and qty > 0:
            j["status"] = ""                                     # 남은 수량은 10분 뒤 다시(최대 4번)

    def rebalance_day(self, d: dt.date) -> bool:
        return self.first_open_of_month(d) or not self.S.st["init_done"]

    def job_rebalance(self) -> None:
        d = today()
        if not self.rebalance_day(d) or self.S.st["halt"]:
            return
        plan = self.plan_for(d)
        w = self.weights(plan)
        idle_key = self.idle_key(plan)
        acct = self.account()
        B = self.bases(acct, w)
        tgt = self.targets(acct, w, idle_key)
        band = max(B["total"] * 0.005, 100_000)
        sent: list[str] = []                                   # 이번 리밸런싱 주문번호(알림은 실제 체결 기준)
        self.cancel_etf_buys()                                 # 다시 시작한 경우: 앞서 걸어 둔 ETF 매수부터 정리(두 번 사지 않게)
        for rnd in range(4):                                   # 매도 → 매수, 미체결은 1분 뒤 새 가격으로 다시(마지막은 시장가)
            if self.S.st["halt"]:
                break
            acct = self.account()
            H = acct["holdings"]
            todo = {c: t - (H[c]["value"] if c in H else 0.0) for c, t in tgt.items()}
            todo = {c: v for c, v in todo.items() if abs(v) >= band}
            if not todo:
                break
            last = rnd == 3
            for c, v in sorted(todo.items(), key=lambda x: x[1]):     # 매도 먼저
                if v >= 0:
                    continue
                px = self.kis.price(c)["prpr"]
                q = min(int(-v // px), H.get(c, {}).get("sellable", 0)) if px > 0 else 0
                r_ = self.send("rebalance", c, "sell", q, floor_tick(px - tick_etf(px), etf=True), market=last, why=f"리밸런싱{rnd}") if q > 0 else None
                if r_:
                    sent.append(r_["odno"])
            time.sleep(15)
            for c, v in sorted(todo.items(), key=lambda x: -x[1]):
                if v <= 0:
                    continue
                px = self.kis.price(c)["prpr"]
                if px <= 0:
                    continue
                lim = ceil_tick(px + tick_etf(px), etf=True)
                cash = self.kis.buyable(c, lim)
                q = min(int(min(v, cash * 0.995) // lim), int(B["total"] * MAX_ETF_PCT // lim))
                r_ = self.send("rebalance", c, "buy", q, lim, market=last, why=f"리밸런싱{rnd}", cap_value=B["total"] * MAX_ETF_PCT) if q > 0 else None
                if r_:
                    sent.append(r_["odno"])
            time.sleep(60)
            if last:
                break                                          # 마지막(시장가)은 걸어 둠 — 모의투자처럼 조금씩 체결되면 그대로 쌓이고, 남은 건 10분마다 하는 '모자란 만큼 채우기'가 이어 받음
            for f in self.kis.fills(d):                        # 남은 리밸런싱 주문 취소 → 다음 회차에 새 가격으로
                if f["left"] > 0 and not f["orig"] and f["code"] in tgt and not self.dry:
                    try:
                        self.kis.cancel(f["odno"], f["orgno"])
                    except KISError as e:
                        self.S.log(f"리밸런싱 취소 실패 {f['code']}: {e}")
            time.sleep(3)
        with self.S.lock:
            self.S.st["init_done"] = True
        self.S.save()
        remain = {}
        try:                                                    # 아직 목표에 모자란 수량(알림용)
            H2 = self.account()["holdings"]
            for c_, t_ in tgt.items():
                gap_ = t_ - (H2[c_]["value"] if c_ in H2 else 0.0)
                if gap_ >= band:
                    px_ = self.kis.price(c_)["prpr"]
                    if px_ > 0 and gap_ >= 1.5 * px_:              # 한두 주 차이(호가·단주 반올림)는 알리지 않음
                        remain[c_] = int(gap_ // px_)
        except Exception as e:  # noqa: BLE001
            self.S.log(f"리밸런싱 뒤 잔고 확인 실패: {e!r}")
        self.tell(f"⚖ 리밸런싱(관리 자산 {B['total'] / 1e4:,.0f}만원 기준): " + self.fill_text(sent, d, remain))

    def fill_text(self, odnos: list, d: dt.date, remain: dict | None = None) -> str:
        """주문번호들의 실제 체결 요약: '단기채 ETF 매수 12주 체결(132만원)·남은 64주'."""
        remain = remain or {}
        if not odnos:
            return "차이가 작아 매매 없음"
        agg: dict = {}
        try:
            for f in self.kis.fills(d):
                if f["odno"] in odnos and not f.get("orig"):
                    a = agg.setdefault((f["code"], f["side"]), [0, 0, 0.0])
                    a[0] += int(f["qty"]); a[1] += int(f["filled"]); a[2] += int(f["filled"]) * float(f["avg"] or 0)
        except KISError as e:
            return f"주문 {len(odnos)}건(체결 확인 실패: {e})"
        parts, short = [], False
        for (c, side), (q, got, amt) in sorted(agg.items(), key=lambda x: x[0][1] != "sell"):
            rem = remain.get(c, 0) if side == "buy" else 0
            parts.append(f"{ETF_NAME.get(c, c)} {'매수' if side == 'buy' else '매도'} {got}주 체결" + (f"({amt / 1e4:,.0f}만원)" if got else "")
                         + (f"·남은 {rem}주" if rem else ""))
            short |= rem > 0
        txt = " · ".join(parts) if parts else f"주문 {len(odnos)}건"
        if short:
            txt += " — 못 산 만큼은 장중 10분마다 다시 채웁니다" + (" (모의투자는 서버가 체결 물량을 제한해 느릴 수 있음)" if self.env == "paper" else "")
        return txt

    def cancel_etf_buys(self) -> int:
        """아직 체결 안 된 ETF 매수 주문(로봇이 낸 쉬는 돈·고정 비중 ETF)을 취소 → 새 가격·새 금액으로 다시 내기 전에."""
        if self.dry:
            return 0
        codes, n = set(ETF.values()), 0
        F = self.kis.fills(today())
        gone = {f["orig"] for f in F if f.get("orig")}              # 이미 취소·정정을 낸 원주문
        for f in F:
            if f["side"] == "buy" and f["left"] > 0 and not f.get("orig") and not f.get("cancelled") and f["code"] in codes and f["odno"] not in gone:
                try:
                    self.kis.cancel(f["odno"], f["orgno"])
                    n += 1
                except KISError as e:
                    self.S.log(f"ETF 매수 취소 실패 {f['code']}: {e}")
        if n:
            time.sleep(3)
        return n

    def monitor_once(self) -> None:
        """손절 감시 한 번: 보유(owned)·오늘 체결 중인 매수(pending)·꼭 팔 목록(must_sell). 한 종목의 오류가 다른 종목을 막지 않음."""
        owned, pend = self.S.st["owned"], self.S.st["pending"]
        if not owned and not pend:
            return
        err: Exception | None = None
        try:
            H = self.with_managed(self.kis.balance())["holdings"]
            self.sync_owned(H)
        except (KISError, requests.RequestException) as e:     # 잔고 조회가 안 돼도 우리 기록의 수량으로 감시·손절은 계속
            H, err = None, e
        with self.S.lock:
            must = self.S.st["must_sell"]
            for c in [c for c in must if c not in owned and c not in pend]:
                del must[c]                                    # 다 팔림
            watch = {c: (o.get("stop", 0), o["qty"], o.get("name", c)) for c, o in owned.items()}
            for c, p in pend.items():                          # 오늘 산 것(취소 정리 전): 잔고에 들어온 만큼
                if c not in watch and H and H.get(c, {}).get("qty", 0) > 0:
                    watch[c] = (p.get("stop", 0), H[c]["qty"], p.get("name", c))
        ok = 0
        for code, (stop, qty, nm) in watch.items():
            try:
                self._watch_one(code, stop, qty, nm, H)
                ok += 1
            except Exception as e:  # noqa: BLE001
                err = e
                self.S.log(f"감시 오류 {code}: {e!r}")
        if err is not None and (H is None or not ok):
            raise err

    def _watch_one(self, code: str, stop: float, qty: int, nm: str, H: dict | None) -> None:
        owned, pend, must, d = self.S.st["owned"], self.S.st["pending"], self.S.st["must_sell"], str(today())
        if code not in must:
            if stop <= 0:
                return
            pq = self.kis.price(code)
            if not 0 < pq["prpr"] <= stop:
                return
            if pq["sdpr"] > 0 and stop > pq["sdpr"] and code in owned and owned[code].get("since") != d:
                # 어제 종가가 손절가보다 낮을 수 없음 → 손절가 자료가 어긋남(분할 등). 오늘 산 종목은 예외
                self.alert_once(f"stopodd{code}", f"⚠ {nm} 손절가 {stop:,.0f}가 어제 종가 {pq['sdpr']:,.0f}보다 높아"
                                                  " 자료가 어긋난 것으로 보고 자동 손절을 멈췄습니다. 확인해 주세요.")
                return
            with self.S.lock:
                must[code] = {"why": "손절", "day": d}          # 한 번 닿으면 다 팔릴 때까지(재시작·다음 날에도) 계속 팖
            self.S.save()
            self.alert_once(f"stop{code}", f"🛑 손절: {nm} {qty}주 매도 (현재가 {pq['prpr']:,.0f} ≤ 손절가 {stop:,.0f})")
        if code in pend and not self.dry:                      # 아직 남은 매수 주문부터 취소
            try:
                self.kis.cancel(pend[code]["odno"], pend[code].get("orgno", ""))
            except KISError:
                pass
        h = H.get(code) if H is not None else None
        q = qty if H is None else (min(qty, h["sellable"]) if h else 0)      # 이미 낸 매도 수량은 주문 가능 수량에서 빠짐 → 안 팔린 것만 다시
        if q <= 0:
            return
        t = self._sell_try.get(code)
        if t is None or t[0] != d:
            t = self._sell_try[code] = [d, 0, 0.0]
        if time.time() < t[2]:
            return
        t[1] += 1
        t[2] = time.time() + SELL_WAIT[min(t[1], len(SELL_WAIT)) - 1]
        why = must.get(code, {}).get("why", "손절")
        if self.send("monitor", code, "sell", q, market=True, why=f"{why}#{now_kst():%H%M%S}"):
            self.S.log(f"매도 주문 {nm} {q}주 ({why}, {t[1]}번째)")
        elif t[1] >= 5:
            self.alert_once(f"stopfail{code}", f"⚠ {nm} 매도({why})가 {t[1]}번 실패했습니다(하한가·거래 정지·증권사 장애?). 팔릴 때까지 2분마다 계속 시도합니다.")

    def job_close(self) -> None:
        d = today()
        try:
            self.settle_pending(cancel=False)
        except Exception as e:  # noqa: BLE001
            self.S.log(f"마감 때 매수 정리 실패: {e!r}")
        plan = self.plan_after_close(d) or self.plan_for(d)
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        H = acct["holdings"]
        for _ in range(3):                                     # 마감 무렵 팔린 종목을 오늘 안에 정리(잔고를 몇 번 더 확인)
            if not self.sync_owned(H):
                break
            time.sleep(11)
            acct = self.account()
            B, H = self.bases(acct, w), acct["holdings"]
        owned = self.S.st["owned"]
        with self.S.lock:
            eqh = self.S.st["eq_hist"]
            prev = eqh.get(str(self.prev_open(d)))
            eqh[str(d)] = B["total"]
            for k_ in sorted(eqh)[:-400]:
                del eqh[k_]
        self.S.save()
        fills = [f for f in self.kis.fills(d) if f["filled"] > 0]
        L = [f"📊 {d} 마감 · 관리 자산 {B['total'] / 1e4:,.0f}만원" + (f" ({(B['total'] / prev - 1) * 100:+.2f}%)" if prev else "")]
        if fills:
            L.append("체결: " + ", ".join(f"{'매수' if f['side'] == 'buy' else '매도'} {self.name(plan, f['code'])} {f['filled']}주@{f['avg']:,.0f}"
                                         for f in fills))
        kr_val = sum(H[c]["value"] for c in owned if c in H)
        L.append(f"한국 주식 {len(owned)}종목 · 관리 자산의 {kr_val / B['total'] * 100:.1f}%" if B["total"] else "관리 자산 0")
        for c, o in owned.items():
            h = H.get(c)
            if h:
                L.append(f"  {o.get('name', c)} {h['qty']}주 {(h['price'] / h['avg'] - 1) * 100 if h['avg'] else 0:+.1f}% · 손절 {o['stop']:,.0f}")
        for code in sorted(set(ETF.values())):
            if code in H and B["total"]:
                L.append(f"{ETF_NAME.get(code, code)} {H[code]['value'] / B['total'] * 100:.1f}%")
        L.append(f"현금 {acct['cash_d2'] / 1e4:,.0f}만 · 다음 주문 크기는 그때 총평가액으로 다시 계산")
        if acct["other"] > 0:
            L.append(f"(사람이 산 종목 {acct['other'] / 1e4:,.0f}만원은 관리 자산에서 뺌)")
        if self.S.st["pending"]:
            L.append(f"⚠ 정리 안 된 매수 주문 {len(self.S.st['pending'])}건 — 다음 날 아침 다시 확인")
        if plan:
            miss = [p for p in plan["positions"] if not p["exit"] and p["sym"].split(".")[0] not in owned]
            if miss:
                L.append(f"모델에는 있으나 계좌에 없는 종목 {len(miss)}개(시가 조건·잔량 등으로 못 산 것 — 따라 사지 않음)")
        if self.S.st["halt"]:
            L.append(f"⏸ 멈춤 상태: {self.S.st['halt_reason']}")
        self.tell("\n".join(L))

    # ───── 텔레그램 명령 ─────
    def poll_commands(self, wait: int = 0) -> None:
        """텔레그램에서 온 것 처리: 글 명령(/상태 등)과 대시보드 단추. 정해 둔 채팅(TELEGRAM_CHAT_ID)에서 온 것만 받음.
        wait > 0이면 그만큼(초) 새 소식을 기다림(따로 도는 텔레그램 스레드에서 씀 → 단추가 1초 안팎으로 반응)."""
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        if not tok or not chat:
            if wait:
                time.sleep(wait)
            return
        try:
            r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates",
                             params={"offset": self.S.st["tg_offset"] + 1, "timeout": wait, "allowed_updates": json.dumps(["message", "callback_query"])},
                             timeout=15 + wait)
            res = r.json()
        except (requests.RequestException, ValueError):
            if wait:
                time.sleep(5)
            return
        if not isinstance(res, dict) or not res.get("ok"):      # 토큰 오류(401)·다른 곳에서 같은 봇을 읽는 중(409)·너무 잦음(429)은 기다리지 않고 바로 답이 옴
            self._tg_refused(res if isinstance(res, dict) else {}, wait)      # → 쉬지 않고 다시 부르면 1초에 여러 번씩 끝없이 돎
            return
        ups = res.get("result") or []
        for u in ups:
            with self.S.lock:
                self.S.st["tg_offset"] = max(self.S.st["tg_offset"], u["update_id"])
            try:
                if u.get("callback_query"):
                    self.on_button(u["callback_query"], chat)
                    continue
                self.on_text(u.get("message") or {}, chat)
            except Exception as e:  # noqa: BLE001  — 텔레그램 처리 오류가 매매를 막지 않게
                self.S.log(f"텔레그램 처리 오류: {e!r}")
        if ups:                                                  # 온 것이 없으면 바뀐 것도 없음
            self.S.save()

    def _tg_refused(self, res: dict, wait: int) -> None:
        """텔레그램이 받기를 거절함: 까닭은 1시간에 한 번만 기록하고, 잠깐 쉬었다 다시(텔레그램이 쉬라는 시간이 있으면 그만큼, 5분까지)."""
        if time.time() - getattr(self, "_tg_bad_t", 0) > 3600:
            self._tg_bad_t = time.time()
            self.S.log(f"텔레그램 받기 거절 {res.get('error_code', '')}: {str(res.get('description', ''))[:120]} — 쉬었다 다시(단추·명령만 늦어짐, 매매는 그대로)")
        if wait:
            try:
                sec = float((res.get("parameters") or {}).get("retry_after") or 0)
            except (TypeError, ValueError, AttributeError):
                sec = 0.0
            time.sleep(min(max(sec, 10.0), 300.0))

    def on_text(self, m: dict, chat: str) -> None:
        if str(m.get("chat", {}).get("id")) != str(chat):
            return
        t = (m.get("text") or "").strip().split()[0].lower() if (m.get("text") or "").strip() else ""
        t = t.split("@")[0]
        if t in ("/stop", "/멈춤"):
            self.set_halt(True, "텔레그램 명령")
        elif t in ("/resume", "/재개"):
            self.set_halt(False, "")
        elif t in ("/status", "/상태"):
            self.tell(self.status_text())
        elif t in ("/plan", "/계획"):
            n = now_kst()
            p = self.plan_after_close(n.date()) if n.hour >= 16 else self.plan_for(n.date())
            self.tell(self.plan_summary(p) if p else "아직 계획이 없습니다.")
        elif t in ("/dash", "/dashboard", "/menu", "/대시보드", "/메뉴", "/start"):
            self.dash_new()
        elif t in ("/help", "/도움"):
            self.tell("명령: /대시보드 /상태 /계획 /멈춤 /재개")

    def set_halt(self, on: bool, why: str) -> None:
        with self.S.lock:
            if on:
                self.S.st["halt"], self.S.st["halt_reason"] = True, why
            else:
                self.S.st["halt"], self.S.st["halt_reason"], self.S.st["err"] = False, "", 0
        self.S.save()
        self.publish(force=True)
        self.tell("⏸ 멈춤: 신규 매수·리밸런싱을 하지 않습니다. 손절·규칙 매도는 계속합니다. /재개 로 풀기" if on else "▶ 재개했습니다.")

    # ───── 텔레그램 대시보드(메시지 한 장을 단추로 바꿔 가며 보는 창) ─────
    def tg_api(self, method: str, payload: dict) -> dict:
        tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not tok:
            return {}
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/{method}", json=payload, timeout=20)
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            self.S.log(f"텔레그램 {method} 실패 {type(e).__name__}")
            return {}
        if not d.get("ok") and "not modified" not in str(d.get("description", "")):
            self.S.log(f"텔레그램 {method} 거절: {str(d.get('description', ''))[:120]}")
        return d

    def dash_state(self) -> dict:
        """대시보드 화면에 쓸 자료(증권사 조회 없이 지금 아는 값만 — 단추를 눌러도 주문·감시가 밀리지 않게)."""
        n = now_kst()
        d = n.date()
        S = {"now": n.isoformat(timespec="seconds"), "today": str(d), "env": self.env}
        with self.S.lock:
            st = self.S.st
            S.update(halt=st["halt"], halt_reason=st["halt_reason"], err=st["err"], init_done=st["init_done"], live_start=st["live_start"],
                     owned=json.loads(json.dumps(st["owned"])), pending=json.loads(json.dumps(st["pending"])),
                     must_sell=dict(st["must_sell"]), eq_hist=dict(st["eq_hist"]),
                     jobs={k: v.get("status") for k, v in st["jobs"].get(str(d), {}).items() if not k.startswith("_")})
        S["snap"] = dict(self._snap) if self._snap else {}
        S["alive"] = time.time() - self._beat.get("main", 0) < 300
        try:
            op = self.is_open(d)
            S["is_open"] = op
            if op:
                o, c = self.session(d)
                S["session"] = [o.strftime("%H:%M"), c.strftime("%H:%M")]
                for name, t0, t1 in self.schedule(d):
                    if name != "catchup" and S["jobs"].get(name) != "done" and n < t1:
                        S["next"] = {"name": name, "t": t0.strftime("%H:%M")}
                        break
                S["sched"] = TD.schedule_rows(self.schedule(d))
        except Exception as e:  # noqa: BLE001
            S["is_open"] = None
            self.S.log(f"대시보드 장 시간 확인 실패: {e!r}")
        S["journal"] = self.S.today_journal()
        plan = self.plan_after_close(d) or self.plan_for(d)
        S["plan"] = plan
        names = {}
        for s_, nm in ((plan or {}).get("names") or {}).items():
            names[s_.split(".")[0]] = nm
        for c, o in list(S["owned"].items()) + list(S["pending"].items()):
            names.setdefault(c, o.get("name", c))
        names.update(ETF_NAME)
        S["names"] = names
        try:
            S["flows"] = json.loads(read_text(self.S.d / "flows.json")) if (self.S.d / "flows.json").exists() else []
        except (ValueError, OSError):
            S["flows"] = []
        intra = []
        f = self.S.d / "intraday" / f"{d}.jsonl"
        if f.exists():
            for line in read_text(f).splitlines():
                try:
                    intra.append(json.loads(line))
                except ValueError:
                    pass
        S["intraday"] = intra
        errs = []
        lf = self.S.d / "logs" / f"{n:%Y-%m}.log"
        if lf.exists():
            try:
                with open(lf, "rb") as fh:
                    fh.seek(0, 2)
                    fh.seek(max(0, fh.tell() - 300_000))
                    lines = fh.read().decode("utf-8", "replace").splitlines()
            except OSError:
                lines = []
            for line in lines:
                if line.startswith(str(d)) and any(k in line for k in ("⚠", "오류", "실패", "🛑")) and "Traceback" not in line:
                    errs.append(line[11:19] + " " + line[20:].replace("텔레그램: ", "", 1).split(" / ")[0])
        S["errors"] = errs[-30:]
        ver = ""
        try:                                                    # 윈도우 자동 업데이트가 남기는 버전(커밋 앞 7자리)
            if (ROOT / "VERSION").exists():
                ver = read_text(ROOT / "VERSION").strip()[:12]
        except OSError:
            pass
        S["cfg"] = {"folder": self.S.d.name, "version": ver, "weights": dict(W), "max_stock": MAX_STOCK_PCT, "max_etf": MAX_ETF_PCT,
                    "max_orders": MAX_ORDERS_DAY, "mon_gap": 3 if self.env == "real" else 10,
                    "heartbeat": os.environ.get("HEARTBEAT_URL", "").startswith("https://"), "dart": bool(os.environ.get("DART_API_KEY")),
                    "schedule": S.get("sched") or []}
        return S

    def dash_new(self) -> None:
        """대시보드 메시지를 새로 보냄(/대시보드). 이전 대시보드 메시지는 그대로 두고 새 것만 갱신."""
        chat = os.environ.get("TELEGRAM_CHAT_ID", "")
        txt, kb = TD.render("home", self.dash_state())
        d = self.tg_api("sendMessage", {"chat_id": chat, "text": ("🧪모의 " if self.env == "paper" else "") + txt, "reply_markup": kb})
        mid = (d.get("result") or {}).get("message_id")
        if mid:
            with self.S.lock:
                self.S.st["tg_dash"] = {"id": mid, "view": "home"}
            self.S.save()

    def dash_edit(self, chat_id, mid: int, txt: str, kb: dict) -> None:
        self.tg_api("editMessageText", {"chat_id": chat_id, "message_id": mid, "text": ("🧪모의 " if self.env == "paper" else "") + txt,
                                        "reply_markup": kb})

    def on_button(self, cq: dict, chat: str) -> None:
        """대시보드 단추. 정해 둔 채팅의 메시지에서 눌린 것만 처리. 멈춤·재개는 확인 단추(1회용·90초)를 한 번 더 눌러야 실행."""
        msg = cq.get("message") or {}
        cid = msg.get("chat", {}).get("id")
        admins = {x.strip() for x in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",") if x.strip()}
        who = str((cq.get("from") or {}).get("id", ""))
        if str(cid) != str(chat):
            self.tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "허용되지 않은 채팅입니다.", "show_alert": True})
            self.S.log(f"대시보드: 허용 안 된 채팅의 단추 무시(채팅 끝자리 {str(cid)[-4:]})")
            return
        kind, val, nonce = TD.parse(cq.get("data", ""))
        mid = msg.get("message_id")
        note = ""
        if kind in ("ask", "do") and admins and who not in admins:
            self.tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "이 단추는 관리자만 누를 수 있습니다.", "show_alert": True})
            return
        if kind == "ask" and val in ("halt", "resume"):
            nn = os.urandom(4).hex()
            with self.S.lock:
                self.S.st["tg_confirm"] = {"what": val, "nonce": nn, "t": time.time(), "mid": mid}
            self.S.save()
            S = self.dash_state()
            self.tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id")})
            self.dash_edit(cid, mid, TD.confirm_text(val, S), TD.keyboard("home", S["halt"], confirm=val, nonce=nn))
            return
        if kind == "do":
            with self.S.lock:
                c = self.S.st.pop("tg_confirm", None) or {}
            ok = c.get("what") == val and c.get("nonce") == nonce and c.get("mid") == mid and time.time() - float(c.get("t", 0)) <= TD.CONFIRM_SEC
            if not ok:
                note = "확인 시간이 지났거나 오래된 단추라 실행하지 않았습니다."
            elif val == "halt":
                self.set_halt(True, "텔레그램 대시보드")
                note = "멈췄습니다. 손절 감시는 계속합니다."
            elif val == "resume":
                self.set_halt(False, "")
                note = "재개했습니다."
            val = "home"
        if kind == "r":
            if time.time() - getattr(self, "_dash_refresh_t", 0) > 10:
                self._dash_refresh_t = time.time()
                try:
                    self.account()                                  # 잔고 한 번 새로 조회(10초에 한 번까지)
                    note = "잔고를 새로 읽었습니다."
                except Exception as e:  # noqa: BLE001
                    note = f"잔고 조회 실패: {type(e).__name__}"
            else:
                note = "방금 새로 읽었습니다."
        self.tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": note[:190]} if note else {"callback_query_id": cq.get("id")})
        view = val if val in TD.VIEWS else "home"
        txt, kb = TD.render(view, self.dash_state())
        if note and kind == "do":
            txt = f"ℹ {note}\n\n" + txt
        self.dash_edit(cid, mid, txt, kb)
        with self.S.lock:
            self.S.st["tg_dash"] = {"id": mid, "view": view}

    def tg_loop(self) -> None:
        """텔레그램을 따로 도는 스레드에서 받음(주 작업이 매수·리밸런싱 중이어도 단추·/멈춤이 바로 반응)."""
        while True:
            try:
                self.poll_commands(wait=20)
            except Exception as e:  # noqa: BLE001
                self.S.log(f"텔레그램 받기 오류: {e!r}")
                time.sleep(5)

    def status_text(self) -> str:
        try:
            acct = self.account()
            eq = f"관리 자산 {acct['managed'] / 1e4:,.0f}만원 · 현금 {acct['cash_d2'] / 1e4:,.0f}만"
        except KISError as e:
            eq = f"잔고 조회 실패: {e}"
        js = self.S.st["jobs"].get(str(today()), {})
        return (f"{'모의투자' if self.env == 'paper' else '실전'} · {'⏸ 멈춤(' + self.S.st['halt_reason'] + ')' if self.S.st['halt'] else '▶ 작동 중'}\n{eq}\n"
                f"자동매매 보유 {len(self.S.st['owned'])}종목 · 오늘 끝낸 작업: {', '.join(k for k, v in js.items() if v['status'] == 'done') or '없음'}")

    # ───── 상주 ─────
    def run_job(self, name: str, fn) -> None:
        j = self.S.job(name)
        with self.S.lock:
            j["n"] += 1
            j["t"] = time.time()
            j["status"] = "run"
        self.S.save()
        try:
            fn()
            with self.S.lock:
                if j["status"] == "run":                     # 작업 안에서 시각을 미루며 초기화했으면 그대로 둠
                    j["status"] = "done"
                self.S.st["err"] = 0
        except Exception as e:  # noqa: BLE001
            soft = transient(e)                                  # 증권사·통신 장애는 시간 안에서 계속 다시, 멈춤 횟수에도 안 셈
            with self.S.lock:
                j["status"], j["soft"] = "fail", soft
                self.S.st["err"] += 0 if soft else 1
                err = self.S.st["err"]
            self.S.log(f"작업 {name} 오류({j['n']}번째): {e!r}\n{traceback.format_exc()}")
            self.alert_once(f"job{name}", f"⚠ {name} 작업 오류: {type(e).__name__}: {str(e)[:200]} — {'될 때까지 20초마다 다시 시도' if soft else '1분 뒤 다시 시도(최대 3번)'}")
            if err >= 5 and not self.S.st["halt"]:
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"] = True, "작업 오류 5번 연속"
                self.tell("⏸ 오류가 이어져 자동으로 멈췄습니다(손절 감시는 계속). 확인 뒤 /재개")
        finally:
            self.S.save()

    def due(self, name: str) -> bool:
        j = self.S.job(name)
        if name == "catchup" and self.S.job("preopen")["status"] == "done":
            return False
        if j["status"] == "fail" and j.get("soft"):
            return time.time() - j["t"] > 20
        return j["status"] != "done" and j["n"] < 3 and time.time() - j["t"] > 60

    def step(self) -> None:
        """상주 루프 한 번(시각에 맞는 작업 실행). 손절 감시는 따로 도는 스레드가 맡음."""
        if not hasattr(self, "_poll_t"):
            self._poll_t = 0.0
        if env_mtime() != self._env_t:                         # 대시보드에서 설정을 바꿈 → 다시 시작해 새 설정으로
            self.tell("🔄 설정이 바뀌어 실행기를 다시 시작합니다.")
            raise SystemExit(3)
        self.commands()
        n = now_kst()
        d = n.date()
        if time.time() - self._poll_t > 10 and not getattr(self, "_tg_thread", None):
            self._poll_t = time.time()
            self.poll_commands()
        op = self.is_open(d)
        in_ses = op and self.session(d)[0] - dt.timedelta(minutes=30) <= n <= self.session(d)[1] + dt.timedelta(minutes=30)
        if time.time() - self._snap_t > (60 if in_ses else 1800):
            try:
                self.account()
            except Exception as e:  # noqa: BLE001
                self._snap_t = time.time()
                self.S.log(f"잔고 스냅숏 실패: {e!r}")
        self.publish()
        self.update_note()
        ud = self.us_due()
        if ud is not None:
            try:
                self.job_us(ud)
            except Exception as e:  # noqa: BLE001
                self.S.log(f"미국 작업 오류: {e!r}\n{traceback.format_exc()}")
                self.alert_once(f"us_err{ud}", f"⚠ MSTR 작업 오류: {type(e).__name__}: {str(e)[:150]} — 10분 뒤 다시(오늘 밤 최대 4번)")
            finally:
                self.S.save()
        if not op:
            return
        self.S.job("_day")                                    # 감시 스레드에 '오늘은 개장일로 확인됨'을 알림
        for name, t0, t1 in self.schedule(d):
            if t0 <= n < t1 and self.due(name) and self.is_open(d):
                self.run_job(name, self._jobs[name])
                n = now_kst()
        o, c = self.session(d)
        if (self.S.st["init_done"] and not self.S.st["halt"] and o + dt.timedelta(minutes=10) <= n < c - dt.timedelta(minutes=12)
                and time.time() - getattr(self, "_topup_t", 0) >= 600):
            self._topup_t = time.time()                       # 장중 10분마다: 모자란 비중 채우기(부분 체결·멈춤·재시작·입금 뒤에도 목표로)
            try:
                if self.S.st["orders_day"].get(str(d), 0) >= MAX_ORDERS_DAY - TOPUP_KEEP:
                    # 모의투자처럼 아주 조금씩 체결되면 취소·다시 내기가 하루 주문 수 한도를 다 써서 '한도' 경고가 뜨고 마감 전 배분도 막힘 → 남은 몫은 그쪽에 남김
                    if self.S.st.get("topup_cap") != str(d):
                        with self.S.lock:
                            self.S.st["topup_cap"] = str(d)
                        self.S.log("채우기: 오늘 주문 수가 많아 10분마다 채우기를 멈춤(마감 전 배분·손절용 몫을 남김)")
                else:
                    self.job_sweep("채우기")
            except Exception as e:  # noqa: BLE001
                self.S.log(f"채우기 오류(10분 뒤 다시): {e!r}")
            n = now_kst()
        if at(d, dt.time(7, 0)) <= n < o - dt.timedelta(minutes=30) and self.S.st["tok_day"] != str(d) and time.time() - getattr(self, "_tok_t", 0) > 300:
            self._tok_t = time.time()                            # 장 시작 전에 토큰을 새로 받아 장중에 만료되지 않게
            try:
                self.kis.renew()
                self.S.st["tok_day"] = str(d)
                self.S.save()
            except KISError as e:
                self.S.log(f"아침 토큰 갱신 실패(쓰던 토큰으로 계속): {e}")
        evening = c + dt.timedelta(minutes=50) <= n < at(d, dt.time(21, 0)) and self.plan_after_close(d) is None
        morning = at(d, dt.time(7, 10)) <= n < o - dt.timedelta(minutes=10) and self.plan_for(d) is None
        if (evening or morning) and time.time() - self.S.st["plan_try"] > 40 * 60:
            self.start_plan(at(d, dt.time(21, 30)) if evening else o - dt.timedelta(minutes=27))

    def monitor_loop(self) -> None:
        gap = 3 if self.env == "real" else 10
        while True:
            self._beat["mon"] = time.time()
            try:
                n = now_kst()
                d = n.date()
                if self.S.st["cal"].get(str(d), True) and "_day" in self.S.st["jobs"].get(str(d), {}):
                    o, c = self.session(d)
                    if o + dt.timedelta(seconds=40) <= n < c - dt.timedelta(seconds=30):
                        self.monitor_once()
            except Exception as e:  # noqa: BLE001  — 감시 오류는 멈춤 횟수에 안 셈, 30분에 한 번만 알림
                self.S.log(f"감시 오류: {e!r}")
                if time.time() - self._last_mon_alert > 1800:
                    self._last_mon_alert = time.time()
                    self.tell(f"⚠ 손절 감시 오류(계속 다시 시도): {type(e).__name__}: {str(e)[:150]}")
            time.sleep(gap)

    def watchdog(self) -> None:
        """주 작업이나 손절 감시가 멈춰 버리면(오류가 아니라 얼어붙음) 프로그램을 끝냄 → systemd·윈도우 감시기가 몇 초 안에 다시 띄움.
        HEARTBEAT_URL(예: healthchecks.io 주소)을 넣으면 5분마다 불러, 컴퓨터가 통째로 꺼져도 그쪽에서 알림이 오게 함."""
        url, last, bad = os.environ.get("HEARTBEAT_URL", "").strip(), 0.0, 0
        while True:
            time.sleep(20)
            t = time.time()
            bad = 0 if t - self._beat["main"] < 1200 and t - self._beat["mon"] < 300 else bad + 1
            if bad >= 3:
                self.S.log("주 작업 또는 손절 감시가 멈춰 있어 프로그램을 다시 시작합니다")
                os._exit(5)
            if not bad and url.startswith("https://") and t - last > 300:
                last = t
                try:
                    requests.get(url, timeout=10)
                except requests.RequestException:
                    pass

    def loop(self) -> None:
        threading.Thread(target=self.watchdog, name="watchdog", daemon=True).start()
        while True:                                            # 토큰을 먼저 받아 두고(1분 1회 제한) 감시 스레드와 같이 씀
            try:
                self.kis.token()
                break
            except (KISError, requests.RequestException) as e:
                self.S.log(f"증권사 연결 실패: {e}")
                self.publish(force=True, state="증권사 연결 실패", detail=str(e)[:200])
                for _ in range(60):
                    time.sleep(1)
                    self._beat["main"] = self._beat["mon"] = time.time()
                    if env_mtime() != self._env_t:
                        raise SystemExit(3)
                    try:
                        self.commands()                        # 멈춤·재개 같은 명령은 이 동안에도 받음
                    except (KISError, requests.RequestException):
                        pass
        self.tell(f"🤖 자동매매 시작 · {'모의투자' if self.env == 'paper' else '⚠ 실전'} · 관리 자산 전부를 비중대로 운용 · 기록 {self.S.d.name}")
        threading.Thread(target=self.monitor_loop, name="monitor", daemon=True).start()
        threading.Thread(target=self.cmd_loop, name="commands", daemon=True).start()
        self._tg_thread = threading.Thread(target=self.tg_loop, name="telegram-in", daemon=True)
        self._tg_thread.start()
        while True:
            self._beat["main"] = time.time()
            try:
                self.step()
            except SystemExit:
                self.flush(15)                                  # 다시 시작하기 전에 남은 알림을 보냄
                raise
            except Exception as e:  # noqa: BLE001
                self.S.log(f"루프 오류: {e!r}\n{traceback.format_exc()}")
                self.alert_once("loop", f"⚠ 실행기 루프 오류: {type(e).__name__}: {str(e)[:150]} — 계속 돕니다")
                time.sleep(10)
            time.sleep(1)


# ─────────────────────────────── 달력(예비) ───────────────────────────────
_HOL: dict[int, set] = {}


def nyse_closed(y: int) -> set:
    """뉴욕증시 정기 휴장일(규칙으로 계산) — holidays 라이브러리가 없거나 고장 났을 때 대신 씀. 임시 휴장(국장 등)은 모름."""
    def nth(month: int, wd: int, n: int) -> dt.date:          # 그 달 n번째 wd요일(n=-1: 마지막)
        if n > 0:
            d = dt.date(y, month, 1)
            return d + dt.timedelta(days=(wd - d.weekday()) % 7 + 7 * (n - 1))
        d = dt.date(y + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)
        return d - dt.timedelta(days=(d.weekday() - wd) % 7)

    def obs(d: dt.date) -> dt.date:                          # 토요일 → 금요일, 일요일 → 월요일에 쉼
        return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d

    a, (b, c) = y % 19, divmod(y, 100)                       # 부활절(그레고리력) → 성금요일
    dd, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - dd - g + 15) % 30
    i, k = divmod(c, 4)
    L = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * L) // 451
    easter = dt.date(y, (h + L - 7 * m + 114) // 31, (h + L - 7 * m + 114) % 31 + 1)
    s = {nth(1, 0, 3), nth(2, 0, 3), easter - dt.timedelta(days=2), nth(5, 0, -1), nth(9, 0, 1), nth(11, 3, 4),
         obs(dt.date(y, 7, 4)), obs(dt.date(y, 12, 25))}
    if y >= 2022:
        s.add(obs(dt.date(y, 6, 19)))                        # 준틴스
    if dt.date(y, 1, 1).weekday() != 5:                      # 1/1이 토요일이면 전해 12/31에 쉬지 않음
        s.add(obs(dt.date(y, 1, 1)))
    return s


def kr_holidays(years) -> set:
    out = set(EXTRA_CLOSED)
    for y in years:
        if y not in _HOL:                              # 해마다 한 번만 계산(루프가 1초마다 부름)
            s = set()
            try:
                import holidays  # type: ignore
                s |= set(holidays.KR(years=y).keys())
            except Exception:  # noqa: BLE001
                pass
            s |= {dt.date(y, m, dd) for m, dd in FIXED_CLOSED}      # 라이브러리가 없거나 낡아도 양력 고정 휴장일은 지킴
            if y >= 2026:
                s.add(dt.date(y, 7, 17))               # 제헌절(2026년부터 다시 공휴일)
            _HOL[y] = s
        out |= _HOL[y]
    return out


def check(order_test: bool = False) -> int:
    sys.stdout.reconfigure(line_buffering=True)              # 터미널이 중간까지라도 결과를 보여 줄 수 있게
    """연결 점검. order_test=True(모의투자에서만): 단기채 ETF 1주를 현재가보다 10% 낮게 주문했다가 바로 취소해 주문·취소 API를 확인."""
    load_env()
    ok = True
    c = env_config()
    env = c["env"]
    print(f"설정 폴더 {HOME} · 모드 {'모의투자' if env == 'paper' else '실전'}")
    print(f"  한국투자증권 {'모의' if env == 'paper' else '실전'} 키: {'있음' if not c['missing'] else '없음 ⚠ ' + ', '.join(c['missing'])}")
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DART_API_KEY"):
        print(f"  {k}: {'있음' if os.environ.get(k) else '없음 ⚠'}")
    try:
        tr = Trader()
        print(f"  · 기록 폴더 {tr.S.d}")
        b = tr.account()
        print(f"  ✓ 잔고 조회: 총평가 {b['total']:,.0f}원 · 관리 자산 {b['managed']:,.0f}원 · 보유 {len(b['holdings'])}종목 · D+2 현금 {b['cash_d2']:,.0f}원")
        if b["other"] > 0:
            print(f"  · 자동매매가 사지 않은 종목 {b['other']:,.0f}원은 관리 자산에서 빼고 건드리지 않습니다(전용 계좌 권장)")
        p = tr.kis.price("133690")
        print(f"  ✓ 현재가 조회: 나스닥100 ETF {p['prpr']:,.0f}원(기준가 {p['sdpr']:,.0f})")
        print(f"  ✓ 주문 가능 금액: {tr.kis.buyable():,.0f}원")
        print(f"  ✓ 오늘 주문 조회: {len(tr.kis.fills())}건")
        d = today()
        if tr.is_open(d):
            o, c = tr.session(d)
            print(f"  ✓ 오늘 개장일 {o:%H:%M}~{c:%H:%M} · 전 개장일 {tr.prev_open(d)} · 다음 개장일 {tr.next_open(d)}")
        else:
            print(f"  ✓ 오늘 휴장일 · 다음 개장일 {tr.next_open(d)}")
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ 증권 API: {e}")
        return 1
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
                print(f"  ✓ 주문 조회: {f[0] if f else '목록에 아직 없음'}")
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f"  ✗ 주문·취소 시험: {e} (장 시간 09:00~15:20에 다시)")
    if "MSTR" in W:
        try:
            up = tr.kis.us_price(US_SYM)["last"]
            ub = tr.kis.us_balance()
            uq = tr.kis.us_buyable(US_SYM, up) if up else 0
            print(f"  ✓ 미국 MSTR: 현재가 ${up:,.2f} · 보유 {ub['holdings'].get(US_SYM, {}).get('qty', 0)}주 · 달러 예수금 ${ub['usd_cash']:,.2f} · 지금 살 수 있는 수량 {uq}주")
            if uq == 0:
                print("    ⚠ 살 수 있는 수량 0 → 해외주식 거래·통합증거금 신청을 확인하세요(밤에 MSTR을 원화로 삽니다)")
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ 미국 주식 조회 실패: {e} → 해외주식 거래·통합증거금 신청 확인(모의투자는 해외 조회가 안 될 수 있음 — 국내 매매와는 상관없음)")
    tr.tell("🔧 연결 점검 메시지입니다. 이 메시지가 보이면 텔레그램 연결은 정상입니다.")
    tr.flush(25)
    print("  ✓ 텔레그램 점검 메시지 보냄(안 오면 토큰·채팅 번호 확인)")
    return 0 if ok else 1


def wait_config(why: str) -> int:
    """키가 아직 없으면 기다림(대시보드 '연결·설정'에서 넣으면 다시 시작)."""
    t0 = env_mtime()
    print(f"설정 기다림: {why}", flush=True)
    while True:
        write_status("설정 필요", why)
        for _ in range(10):
            time.sleep(1)
            if env_mtime() != t0:
                return 3                                       # systemd·윈도우 감시기가 바로 다시 시작


def single_instance():
    """실행기는 한 번에 하나만(둘이 돌면 같은 주문이 두 번 나감). 잠금을 못 잡으면 None."""
    (HOME / "data").mkdir(parents=True, exist_ok=True)
    fh = open(HOME / "data" / "autotrade.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "plan", "job", "run"])
    ap.add_argument("name", nargs="?", default="")
    ap.add_argument("--dry", action="store_true", help="주문을 내지 않고 기록만")
    ap.add_argument("--order", action="store_true", help="check와 함께: 모의투자에서 주문·취소 시험")
    a = ap.parse_args()
    if a.cmd == "check":
        return check(a.order)
    if a.cmd in ("run", "job"):
        lock = single_instance()                               # noqa: F841 (프로세스가 끝날 때까지 쥐고 있음)
        if lock is None:
            print("다른 실행기가 이미 돌고 있습니다 — 30초 뒤 끝냄", flush=True)
            time.sleep(30)
            return 4
    if a.cmd == "run":
        load_env()
        c = env_config()
        why = ("키 없음: " + ", ".join(c["missing"])) if c["missing"] else ""
        if not why and c["env"] == "real" and os.environ.get("ALLOW_REAL", "").lower() != "yes":
            why = "실전은 ALLOW_REAL=yes 필요"
        if why:
            return wait_config(why)
    tr = Trader(dry=a.dry)
    if a.cmd == "plan":
        ok = tr.make_plan()
        tr.flush()
        return 0 if ok else 1
    if a.cmd == "job":
        fn = dict(tr._jobs, monitor=tr.monitor_once).get(a.name)
        if not fn:
            print("작업 이름: preopen, catchup, buys, cancel, sweep, rebalance, monitor, close")
            return 2
        fn()
        tr.flush()
        return 0
    tr.loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
