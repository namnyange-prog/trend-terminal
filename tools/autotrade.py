# -*- coding: utf-8 -*-
"""한 계좌 자동매매 실행기 — 클라우드 서버에서 상주(systemd)하며 한국투자증권 계좌 하나에 주문을 냅니다.

전략(계획 파일의 값을 씀, 지금은 tools/live.py): 한국 돌파 70% + 나스닥100 ETF 30%.
자본 크기: 주문할 때마다 계좌를 다시 조회해 '자동매매가 관리하는 자산 총평가액 × 비중'으로 정합니다
(수익·손실·입금이 바로 반영. 사람이 직접 산 종목은 총액에서 빼고 건드리지 않음).

하루 흐름(한국 시간, 개장일. 시각은 그날 개장 O·마감 C 기준 — 보통 O=09:00, C=15:30, 새해 첫 거래일 O=10:00):
  전날 C+50분~21:00   주문 계획 만들기(tools/live.py, 그날 종가 기준) → 텔레그램 '다음 거래일 자동 주문 예정'
  07:10~O-10분        계획이 없으면 다시 시도(끝내 없으면 그날 신규 매수 쉼, 손절 감시는 계속)
  O-25분              규칙 매도(장전 동시호가 시장가) · 장부에 없는 자동매매 종목 정리 · 매수 자금 마련(쉬는 돈 ETF 매도)
  O+30초              시가 확인 → 매수(시가 ≤ 지정가, 시가 > 손절가일 때만 지정가. 빠진 수만큼 예비 종목. VI로 시가가 늦으면 몇 분 기다림)
  O+6분               미체결 매수 취소 · 체결분 기록(취소가 확인될 때까지 다시)
  O+10분              남은 현금 → 목표 비중에 모자란 곳(나스닥 ETF·한국 몫 쉬는 돈)부터 채움(입금도 이렇게 반영)
  O+15분              (매월 첫 거래일·처음 시작한 날) 리밸런싱: 나스닥100 ETF 30 · 한국 몫 70(주식+쉬는 돈)
  O+40초~C-30초       손절 감시(별도 스레드: 실전 약 3초, 모의 약 10초마다. 다른 작업 중에도 멈추지 않음)
  C-25분              장중 손절·매도로 생긴 현금 → 목표 비중대로
  C+10분              잔고 대조·하루 보고
개장이 O+5분까지 안 되면 1시간 늦은 개장(수능일 등)으로 보고 그날 시각을 모두 1시간 미룸, 그 뒤에도 안 되면 휴장.
가격 기준: 액면분할·권리락 등으로 모델 종가와 증권사 기준가가 다르면 그 비율로 손절가를 맞춤(신호 뒤 바뀐 종목은 사지 않음).

안전장치: 모의투자 기본(KIS_ENV=paper) · 실전은 ALLOW_REAL=yes 필요 · 텔레그램 /멈춤(신규 매수·리밸런싱 중지, 손절·규칙 매도는 계속)
· 작업은 하루 한 번(실패하면 시간 안에서 1분 간격 최대 3번) · 주문 전에 '보내는 중' 기록 → 재시작·끊김에도 같은 주문 두 번 안 냄
· 주문 하나·하루 주문 수 한도 · 작업 오류 5번 연속이면 자동 멈춤 · 휴장일은 증권사 휴장일 조회(실전) + 개장 확인
· 오래된 계획(전 개장일 종가 기준이 아닌 것)으로는 주문하지 않음 · 모의투자와 실전은 기록을 따로 둠(계좌별 폴더)

사용:
  python tools/autotrade.py check [--order]   # 연결 점검(주문 없음). --order: 모의투자에서 1주 주문·취소 시험(장 시간)
  python tools/autotrade.py plan              # 주문 계획 만들기(주문 없음)
  python tools/autotrade.py job 이름 [--dry]   # 작업 하나만(preopen, buys, cancel, sweep, rebalance, monitor, close)
  python tools/autotrade.py run               # 상주 실행(서버)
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
import threading
import time
import traceback
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from kis import KIS, KISError, ceil_tick, env_config, floor_tick, tick_etf  # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
W = {"KR": 0.70, "NDX": 0.30}          # tools/live.py와 같음(계획 파일 값을 우선)
ETF = {"SPX": "360750", "GOLD": "411060", "USD": "261240", "NDX": "133690", "KTB": "148070", "BOND": "153130"}
ETF_NAME = {"360750": "S&P500 ETF", "411060": "금현물 ETF", "261240": "달러선물 ETF", "133690": "나스닥100 ETF",
            "148070": "국고채10년 ETF", "153130": "단기채 ETF"}
PROBE = "069500"              # 개장 확인용(KODEX 200)
MAX_STOCK_PCT = 0.16          # 종목 하나 매수 한도: 관리 자산의 16%(모델 최대 = 한국 몫 70% × 20% = 14%)
MAX_ETF_PCT = 0.80            # ETF 주문 하나 한도: 관리 자산의 80%(처음 시작한 날 쉬는 돈 약 70%를 한 번에 사는 경우)
MAX_ORDERS_DAY = 60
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
        fresh = not self.sf.exists()
        self.st = json.loads(read_text(self.sf)) if not fresh else {}
        if fresh:                                    # 새 계좌 폴더는 멈춤으로 시작 → 대시보드 [자동매매 시작]이나 텔레그램 /재개로 켬
            self.st["halt"], self.st["halt_reason"] = True, "시작 전 — 대시보드 [자동매매 시작] 또는 텔레그램 /재개"
        for k, v in (("halt", False), ("halt_reason", ""), ("tg_offset", 0), ("jobs", {}), ("owned", {}), ("eq_hist", {}),
                     ("err", 0), ("plan_try", 0.0), ("init_done", False), ("alerts", {}), ("cal", {}), ("pending", {}),
                     ("live_start", ""), ("orders_day", {}), ("session", {}), ("stop_n", {})):
            self.st.setdefault(k, v)

    def save(self) -> None:
        with self.lock:
            tmp = self.sf.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False, indent=1), encoding="utf-8")
            replace_file(tmp, self.sf)

    def log(self, msg: str) -> None:
        line = f"{now_kst():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        with self.lock, open(self.d / "logs" / f"{now_kst():%Y-%m}.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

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
            return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]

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
        self._jobs = {"preopen": self.job_preopen, "buys": self.job_buys, "cancel": self.job_cancel, "sweep": self.job_sweep,
                      "rebalance": self.job_rebalance, "sweep_pm": self.job_sweep, "close": self.job_close}

    # ───── 알림 ─────
    def tell(self, text: str) -> None:
        self.S.log("텔레그램: " + text.replace("\n", " / ")[:300])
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
        return [("preopen", m(o, -25), m(o, -2)), ("buys", m(o, 0.5), m(o, 5)), ("cancel", m(o, 6), m(o, 40)),
                ("sweep", m(o, 10), m(o, 60)), ("rebalance", m(o, 15), m(o, 120)), ("sweep_pm", m(c, -25), m(c, -15)),
                ("close", m(c, 10), m(c, 150))]

    def delay_session(self, d: dt.date, why: str) -> None:
        o, c = self.session(d)
        with self.S.lock:
            self.S.st["session"][str(d)] = [(o + dt.timedelta(hours=1)).time().isoformat("minutes"),
                                            (c + dt.timedelta(hours=1)).time().isoformat("minutes")]
            for k in sorted(self.S.st["session"])[:-20]:
                del self.S.st["session"][k]
            js = self.S.st["jobs"].setdefault(str(d), {})
            for name in ("preopen", "buys", "cancel", "sweep", "rebalance"):   # 이미 낸 주문은 기록으로 막히고, 거절된 것만 다시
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

    def plan_after_close(self, d: dt.date) -> dict | None:
        p = self.S.d / "plans" / f"{d}.json"
        return json.loads(read_text(p)) if p.exists() else None

    def weights(self, plan: dict | None) -> dict:
        w = dict(plan["weights"]) if plan and plan.get("weights") else dict(W)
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
    def account(self) -> dict:
        return self.with_managed(self.kis.balance())

    def with_managed(self, b: dict) -> dict:
        managed = set(self.S.st["owned"]) | set(self.S.st["pending"]) | set(ETF.values())
        other = sum(h["value"] for c, h in b["holdings"].items() if c not in managed)      # 사람이 직접 산 종목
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
                    if j.get("status") != "done" and n < t1:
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

    def commands(self) -> None:
        """대시보드 명령(cmd 폴더의 파일): halt, resume, plan, reload, snapshot."""
        for f in sorted((self.S.d / "cmd").glob("*.json")):
            try:
                c = json.loads(read_text(f)).get("cmd", "")
            except ValueError:
                c = ""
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
            if key_ != "KR":
                tgt[ETF[key_]] = tgt.get(ETF[key_], 0.0) + B["total"] * v
        tgt[ETF[idle_key]] += max(B["kr"] - stock_val, 0.0) * 0.99
        return tgt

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
        known = {r.get("odno") for r in self.S.today_journal() if r.get("odno")}
        for f in self.kis.fills(today()):
            if f["code"] == code and f["side"] == side and f["qty"] == int(qty) and f["odno"] not in known and not f["orig"]:
                self.S.journal({"key": key, "ok": True, "odno": f["odno"], "orgno": f["orgno"], "recovered": True})
                self.S.log(f"끊겼던 주문 확인: {key} → {f['odno']}")
                return {"odno": f["odno"], "orgno": f["orgno"]}
        return None

    def send(self, job: str, code: str, side: str, qty: int, price: float = 0, market: bool = False, why: str = "",
             cap_value: float | None = None) -> dict | None:
        key = f"{job}|{code}|{side}|{why}"
        J = self.S.today_journal()
        done = [r for r in J if r.get("key") == key and "ok" in r]
        if any(r["ok"] for r in done):
            self.S.log(f"이미 낸 주문: {key}")
            return None
        if any(r.get("key") == key and r.get("stage") == "intent" for r in J) and not done and not self.dry:
            got = self.find_sent(key, code, side, qty)                # 보내다 끊긴 주문: 증권사 주문 목록에서 찾기
            if got:
                return got
        with self.S.lock:
            n_day = self.S.st["orders_day"].get(str(today()), 0)
            over = n_day >= MAX_ORDERS_DAY
            if not over:
                self.S.st["orders_day"] = {str(today()): n_day + 1}
        if over:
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
        self.S.journal(dict(rec, stage="intent"))
        try:
            r = self.kis.order(code, side, int(qty), price, market)
        except KISError as e:
            if e.code == "NET":                                       # 응답이 끊김 → 접수됐을 수 있으니 다시 보내지 않고 주문 목록에서 확인
                seen = False
                for _ in range(3):
                    time.sleep(2)
                    try:
                        got = self.find_sent(key, code, side, qty)
                        seen = True
                    except KISError:
                        continue
                    if got:
                        return got
                self.alert_once(f"net{job}{code}{side}", f"⚠ {'매수' if side == 'buy' else '매도'} {self.name(None, code)} {qty}주 주문 중 연결이 끊겼고"
                                                         " 접수를 확인하지 못했습니다. 증권사 앱에서 주문 내역을 확인해 주세요.")
                if not seen:                                          # 조회도 안 됨 → '보내는 중'으로 남겨 다음 시도 때 먼저 찾아봄
                    self.S.log(f"주문 접수 확인 못 함 {side} {code}: {e}")
                    return None
            self.S.journal(dict(rec, ok=False, err=str(e)))
            self.S.log(f"주문 실패 {side} {code}: {e}")
            self.alert_once(f"fail{job}{code}{side}", f"⚠ 주문 실패: {'매수' if side == 'buy' else '매도'} {self.name(None, code)} {qty}주 — {e.msg or e.code}")
            return None
        self.S.save()
        self.S.journal(dict(rec, ok=True, odno=r["odno"], orgno=r["orgno"]))
        self.S.log(f"주문 {side} {code} {qty}주 {'시장가' if market else f'{price:,.0f}'} ({why}) → {r['odno']}")
        return r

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
            q = int(amt // lim)
            if q > 0 and self.send(job, c, "buy", q, lim, why=tag, cap_value=B["total"] * MAX_ETF_PCT):
                out.append(f"{ETF_NAME.get(c, c)} +{q * lim / 1e4:,.0f}만")
        return out

    # ─────────────────────────────── 작업 ───────────────────────────────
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
        pos = {p["sym"].split(".")[0]: p for p in plan["positions"]}
        for code, p in pos.items():                       # 손절가: 매일 모델 장부 값 × 가격 기준 비율
            if code in owned and not p["exit"]:
                r, _ = self.basis(code, p.get("close") or 0)
                with self.S.lock:
                    owned[code]["stop"] = float(floor_tick(p["stop"] * r))
        self.S.save()
        proceeds = 0.0
        for code in list(owned):
            h = H.get(code)
            if not h:
                continue
            p = pos.get(code)
            if p is None and owned[code].get("since", "") >= str(d):
                continue                                   # 오늘 산 종목은 어제 계획에 없는 게 정상
            why = "모델 장부에 없음" if p is None else p["exit"]
            if why:
                q = min(owned[code]["qty"], h["sellable"])
                if q > 0 and self.send("preopen", code, "sell", q, market=True, why=str(why)):
                    proceeds += q * h["price"]
                    self.tell(f"📤 시가 매도 주문: {self.name(plan, code)} {q}주 ({why})")
        if self.S.st["halt"] or not plan["orders"]:
            return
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
        queue = [(o, 0) for o in plan["orders"]]
        bought = []
        while queue:
            o, tries = queue.pop(0)
            code = o["sym"].split(".")[0]
            if code in acct["holdings"] or code in self.S.st["owned"] or code in self.S.st["pending"]:
                continue
            r, px = self.basis(code, o.get("close") or 0)
            lim, stp = floor_tick(o["limit"] * r), floor_tick(o["stop"] * r)
            op = px["oprc"] if px.get("vol", 1) > 0 else 0.0         # 오늘 거래가 없으면 아직 시가 없음(VI·거래 정지)
            if op <= 0 and tries < 9 and now_kst() < o_t + dt.timedelta(minutes=4):
                queue.append((o, tries + 1))                       # VI 등으로 이 종목만 시가가 늦음 → 뒤로 미뤄 다시
                if all(t > 0 for _, t in queue):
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
                    queue.append((backups.pop(0), 0))
                continue
            val = B["kr"] * o["w"] / 100
            cash = self.kis.buyable(code, lim)
            qty = int(min(val, cash * 0.995) // lim)
            if qty < 1:
                self.tell(f"↪ 매수 못 함: {self.name(plan, code)} — 살 돈 부족(필요 {val:,.0f}원, 가능 {cash:,.0f}원)")
                continue
            res = self.send("buys", code, "buy", qty, lim, why=f"돌파 {o['g']}", cap_value=B["total"] * MAX_STOCK_PCT)
            if res:
                bought.append(f"{self.name(plan, code)} {qty}주 @{lim:,}(손절 {stp:,})")
                with self.S.lock:
                    self.S.st["pending"][code] = {"stop": stp, "name": self.name(plan, code), "odno": res["odno"], "orgno": res["orgno"],
                                                  "rec": 0, "day": str(d)}
                self.S.save()
        if bought:
            self.tell("📥 매수 주문(지정가, 6분 뒤 미체결 취소):\n  " + "\n  ".join(bought))

    def settle_pending(self, cancel: bool) -> None:
        """매수 주문 정리: (cancel이면) 남은 수량 취소 → 체결분을 자동매매 보유 목록에 기록. 주문이 끝날 때까지 목록에 남겨 둠."""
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

    def job_sweep(self) -> None:
        """남은 현금 → 목표 비중에 모자란 ETF부터(입금도 이렇게 반영). 리밸런싱하는 날은 리밸런싱이 끝난 뒤에만."""
        d = today()
        if self.S.st["halt"]:
            return
        if self.rebalance_day(d) and self.S.job("rebalance")["status"] != "done":
            return
        plan = self.plan_for(d)
        w = self.weights(plan)
        acct = self.account()
        B = self.bases(acct, w)
        excess = self.kis.buyable() - max(100_000, B["total"] * 0.003)
        if excess < max(300_000, B["total"] * 0.005):
            return
        tgt = self.targets(acct, w, (plan or {}).get("kr_idle", "BOND"))
        done = self.buy_toward("sweep" if now_kst().hour < 12 else "sweep_pm", acct, tgt, excess, B, "남은 현금")
        if done:
            self.S.log("남은 현금 배분: " + ", ".join(done))

    def rebalance_day(self, d: dt.date) -> bool:
        return self.first_open_of_month(d) or not self.S.st["init_done"]

    def job_rebalance(self) -> None:
        d = today()
        if not self.rebalance_day(d) or self.S.st["halt"]:
            return
        plan = self.plan_for(d)
        w = self.weights(plan)
        idle_key = (plan or {}).get("kr_idle", "BOND")
        acct = self.account()
        B = self.bases(acct, w)
        tgt = self.targets(acct, w, idle_key)
        band = max(B["total"] * 0.005, 100_000)
        done_txt = []
        for rnd in range(4):                                   # 매도 → 매수, 미체결은 1분 뒤 새 가격으로 다시(마지막은 시장가)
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
                if q > 0 and self.send("rebalance", c, "sell", q, floor_tick(px - tick_etf(px), etf=True), market=last, why=f"리밸런싱{rnd}"):
                    done_txt.append(f"{ETF_NAME.get(c, c)} −{q * px / 1e4:,.0f}만")
            time.sleep(15)
            for c, v in sorted(todo.items(), key=lambda x: -x[1]):
                if v <= 0:
                    continue
                px = self.kis.price(c)["prpr"]
                if px <= 0:
                    continue
                lim = ceil_tick(px + tick_etf(px), etf=True)
                cash = self.kis.buyable(c, lim)
                q = int(min(v, cash * 0.995) // lim)
                if q > 0 and self.send("rebalance", c, "buy", q, lim, market=last, why=f"리밸런싱{rnd}", cap_value=B["total"] * MAX_ETF_PCT):
                    done_txt.append(f"{ETF_NAME.get(c, c)} +{q * lim / 1e4:,.0f}만")
            time.sleep(60)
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
        self.tell(f"⚖ 리밸런싱(관리 자산 {B['total'] / 1e4:,.0f}만원 기준): " + (" · ".join(done_txt) if done_txt else "차이가 작아 매매 없음"))

    def monitor_once(self) -> None:
        """손절 감시 한 번: 보유(owned)와 오늘 체결 중인 매수(pending) 모두."""
        owned, pend = self.S.st["owned"], self.S.st["pending"]
        if not owned and not pend:
            return
        H = self.with_managed(self.kis.balance())["holdings"]
        self.sync_owned(H)
        d = str(today())
        with self.S.lock:
            watch = {c: (o["stop"], o["qty"], o.get("name", c)) for c, o in owned.items() if o.get("stop", 0) > 0}
            for c, p in pend.items():                          # 오늘 산 것(취소 정리 전): 잔고에 들어온 만큼
                if c not in watch and H.get(c, {}).get("qty", 0) > 0 and p.get("stop", 0) > 0:
                    watch[c] = (p["stop"], H[c]["qty"], p.get("name", c))
        for code, (stop, qty, nm) in watch.items():
            pq = self.kis.price(code)
            px = pq["prpr"]
            if not 0 < px <= stop:
                continue
            if pq["sdpr"] > 0 and stop > pq["sdpr"] and code in owned and owned[code].get("since") != d:
                # 어제 종가가 손절가보다 낮을 수 없음 → 손절가 자료가 어긋남(분할 등). 오늘 산 종목은 예외
                self.alert_once(f"stopodd{code}", f"⚠ {nm} 손절가 {stop:,.0f}가 어제 종가 {pq['sdpr']:,.0f}보다 높아"
                                                  " 자료가 어긋난 것으로 보고 자동 손절을 멈췄습니다. 확인해 주세요.")
                continue
            if code in pend and not self.dry:                  # 아직 남은 매수 주문부터 취소
                p = pend[code]
                try:
                    self.kis.cancel(p["odno"], p.get("orgno", ""))
                except KISError:
                    pass
            h = H.get(code)
            q = min(qty, h["sellable"]) if h else 0             # 이미 낸 매도 주문 수량은 주문 가능 수량에서 빠짐 → 안 팔린 것만 다시
            if q <= 0:
                continue
            k = f"{d}|{code}"
            with self.S.lock:
                n = self.S.st["stop_n"].get(k, 0)
                if n < 5:
                    self.S.st["stop_n"][k] = n + 1
                for x in [x for x in self.S.st["stop_n"] if not x.startswith(d)]:
                    del self.S.st["stop_n"][x]
            self.S.save()
            if n >= 5:
                self.alert_once(f"stopfail{code}", f"⚠ {nm} 손절 매도가 5번 넘게 체결되지 않았습니다(하한가·거래 정지?). 확인해 주세요.")
                continue
            if self.send("monitor", code, "sell", q, market=True, why=f"손절{n}"):
                self.alert_once(f"stop{code}", f"🛑 손절 매도: {nm} {q}주 (현재가 {px:,.0f} ≤ 손절가 {stop:,.0f})")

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
            with self.S.lock:
                self.S.st["tg_offset"] = max(self.S.st["tg_offset"], u["update_id"])
            m = u.get("message") or {}
            if str(m.get("chat", {}).get("id")) != str(chat):
                continue
            t = (m.get("text") or "").strip().split()[0].lower() if (m.get("text") or "").strip() else ""
            if t in ("/stop", "/멈춤"):
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"] = True, "텔레그램 명령"
                self.S.save()
                self.tell("⏸ 멈춤: 신규 매수·리밸런싱을 하지 않습니다. 손절·규칙 매도는 계속합니다. /재개 로 풀기")
            elif t in ("/resume", "/재개"):
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"], self.S.st["err"] = False, "", 0
                self.S.save()
                self.tell("▶ 재개했습니다.")
            elif t in ("/status", "/상태"):
                self.tell(self.status_text())
            elif t in ("/plan", "/계획"):
                n = now_kst()
                p = self.plan_after_close(n.date()) if n.hour >= 16 else self.plan_for(n.date())
                self.tell(self.plan_summary(p) if p else "아직 계획이 없습니다.")
            elif t in ("/help", "/도움", "/start"):
                self.tell("명령: /상태 /계획 /멈춤 /재개")
        self.S.save()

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
            with self.S.lock:
                j["status"] = "fail"
                self.S.st["err"] += 1
                err = self.S.st["err"]
            self.S.log(f"작업 {name} 오류({j['n']}번째): {e!r}\n{traceback.format_exc()}")
            self.alert_once(f"job{name}", f"⚠ {name} 작업 오류: {type(e).__name__}: {str(e)[:200]} — 1분 뒤 다시 시도(최대 3번)")
            if err >= 5 and not self.S.st["halt"]:
                with self.S.lock:
                    self.S.st["halt"], self.S.st["halt_reason"] = True, "작업 오류 5번 연속"
                self.tell("⏸ 오류가 이어져 자동으로 멈췄습니다(손절 감시는 계속). 확인 뒤 /재개")
        finally:
            self.S.save()

    def due(self, name: str) -> bool:
        j = self.S.job(name)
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
        if time.time() - self._poll_t > 10:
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
        if not op:
            return
        self.S.job("_day")                                    # 감시 스레드에 '오늘은 개장일로 확인됨'을 알림
        for name, t0, t1 in self.schedule(d):
            if t0 <= n < t1 and self.due(name) and self.is_open(d):
                self.run_job(name, self._jobs[name])
                n = now_kst()
        o, c = self.session(d)
        evening = c + dt.timedelta(minutes=50) <= n < at(d, dt.time(21, 0)) and self.plan_after_close(d) is None
        morning = at(d, dt.time(7, 10)) <= n < o - dt.timedelta(minutes=10) and self.plan_for(d) is None
        if (evening or morning) and time.time() - self.S.st["plan_try"] > 40 * 60:
            self.start_plan(at(d, dt.time(21, 30)) if evening else o - dt.timedelta(minutes=27))

    def monitor_loop(self) -> None:
        gap = 3 if self.env == "real" else 10
        while True:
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

    def loop(self) -> None:
        while True:                                            # 토큰을 먼저 받아 두고(1분 1회 제한) 감시 스레드와 같이 씀
            try:
                self.kis.token()
                break
            except (KISError, requests.RequestException) as e:
                self.S.log(f"증권사 연결 실패: {e}")
                self.publish(force=True, state="증권사 연결 실패", detail=str(e)[:200])
                for _ in range(60):
                    time.sleep(1)
                    if env_mtime() != self._env_t:
                        raise SystemExit(3)
                    try:
                        self.commands()                        # 멈춤·재개 같은 명령은 이 동안에도 받음
                    except (KISError, requests.RequestException):
                        pass
        self.tell(f"🤖 자동매매 시작 · {'모의투자' if self.env == 'paper' else '⚠ 실전'} · 관리 자산 전부를 비중대로 운용 · 기록 {self.S.d.name}")
        threading.Thread(target=self.monitor_loop, name="monitor", daemon=True).start()
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                self.S.log(f"루프 오류: {e!r}\n{traceback.format_exc()}")
                self.alert_once("loop", f"⚠ 실행기 루프 오류: {type(e).__name__}: {str(e)[:150]} — 계속 돕니다")
                time.sleep(10)
            time.sleep(1)


# ─────────────────────────────── 달력(예비) ───────────────────────────────
_HOL: dict[int, set] = {}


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
    tr.tell("🔧 연결 점검 메시지입니다. 이 메시지가 보이면 텔레그램 연결은 정상입니다.")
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
        return 0 if tr.make_plan() else 1
    if a.cmd == "job":
        fn = dict(tr._jobs, monitor=tr.monitor_once).get(a.name)
        if not fn:
            print("작업 이름: preopen, buys, cancel, sweep, rebalance, monitor, close")
            return 2
        fn()
        return 0
    tr.loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
