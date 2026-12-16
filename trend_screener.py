#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
추세추종 스크리너 v4.0  (오닐 CAN SLIM + 미너비니 트렌드 템플릿·VCP)

장 마감 후 실행하면 아래 순서로 종목을 거르고, 계좌에 맞춘 매수 수량·비중까지 계산합니다.

  0단계 시장 상태 : 지수의 분산일·팔로스루 데이로 '상승 확인 / 압력 / 조정' 판정
  1단계 추세      : 트렌드 템플릿 가격 조건 7개 (이동평균 정배열, 52주 고저가 위치)
  2단계 상대강도  : IBD식 RS 등급(1~99) 70 이상  ← 트렌드 템플릿 8번째 조건
  3단계 실적      : 분기 EPS·매출 성장률, EPS 가속, ROE (야후 데이터, 상위 후보만)
  4단계 셋업      : 수축(VCP) 순서, 피벗·손절가, 거래량 수축
  비중 계산       : 위험% = 기본위험 × 시장계수 × 등급계수 × 계좌계수 → 수량 → 비중 상한 적용

설치
  pip install -r requirements.txt

사용 예
  python trend_screener.py --market us --account 50000000
  python trend_screener.py --market kr --account 30000000 --risk 0.75 --phase 방어
  python trend_screener.py --market us --tickers NVDA,ANET,CRWD --no-fundamentals

결과는 screener_output 폴더에 CSV(엑셀로 열림)와 TradingView 관심목록 파일로 저장됩니다.
라이브러리가 내는 경고·오류 메시지는 화면 대신 로그 파일(logs/app.log)에 모읍니다.
투자 권유가 아닙니다. 무료 데이터에는 오류·누락이 있을 수 있으니 주문 전 차트로 확인하세요.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import io
import json
import logging
import logging.handlers
import math
import os
import queue
import re
import sys
import threading
import time
import warnings
from pathlib import Path


def _ascii_ca_bundle() -> None:
    """윈도우 사용자 폴더 이름에 한글이 있으면 야후 접속 라이브러리(curl_cffi)가 인증서 파일을 열지 못합니다
    (curl: (77) error setting certificate verify locations). 인증서 묶음을 영문 경로로 복사해 알려 줍니다.
    yfinance를 불러오기 전에 실행돼야 하므로 이 파일을 가장 먼저 불러옵니다."""
    if os.name != "nt" or os.environ.get("CURL_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE"):
        return
    try:
        import certifi
        src = certifi.where()
        if src.isascii():
            return
        data = Path(src).read_bytes()
        for base in (os.environ.get("PUBLIC"), os.environ.get("ProgramData"), r"C:\Users\Public", r"C:\ProgramData"):
            if not base or not base.isascii():
                continue
            try:
                dst = Path(base) / "TrendTerminal" / "cacert.pem"
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists() or dst.read_bytes() != data:
                    dst.write_bytes(data)
                os.environ["CURL_CA_BUNDLE"] = str(dst)
                return
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass


_ascii_ca_bundle()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import themes as thm  # noqa: E402

warnings.filterwarnings("ignore", category=RuntimeWarning)       # 빈 구간 평균 등 numpy 계산 경고(정상)
warnings.filterwarnings("ignore", message=".*Pyarrow will become a required.*")
pd.set_option("display.unicode.east_asian_width", True)
pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 40)

VERSION = "4.0"
FIELDS = ["Open", "High", "Low", "Close", "Volume"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

# ─────────────────────────── 규칙 상수 (설명서와 동일) ───────────────────────────
# 시장 상태별 1회 위험 계수와 총 투자 비중 상한(%)
MARKET_RULES = {
    "상승 확인": (1.0, 100.0),
    "상승 시도(FTD 후)": (0.5, 50.0),
    "압력 받는 상승": (0.5, 50.0),
    "조정": (0.0, 0.0),
}
GRADE_MULT = {"A": 1.0, "B": 0.75, "C": 0.5, "D": 0.0}
PHASE_MULT = {"확장": 1.25, "보통": 1.0, "방어": 0.5, "회복": 0.25}
PHASE_ALIAS = {"expand": "확장", "normal": "보통", "defense": "방어", "recovery": "회복"}
RISK_CEILING = 2.5            # 1회 위험 절대 상한(%) — 미너비니가 제시한 범위의 위쪽 끝
PYRAMID = [(0.5, 1.000), (0.3, 1.025), (0.2, 1.050)]  # 오닐식 50/30/20, 피벗 대비 +0%/+2.5%/+5%

# 점수 가중치: 한국은 12개월 모멘텀 근거가 약하고 52주 고가 근접 근거가 강해서 가중치를 옮김
SCORE_WEIGHTS = {
    "us": {"rs": 0.35, "fund": 0.25, "setup": 0.30, "prox": 0.10},
    "kr": {"rs": 0.25, "fund": 0.20, "setup": 0.30, "prox": 0.25},
}

INDEX_SPECS = {
    "us": [("^IXIC", "나스닥 종합", "NASDAQ"), ("^GSPC", "S&P 500", "SP500")],
    "kr": [("^KS11", "코스피", "KOSPI"), ("^KQ11", "코스닥", "KOSDAQ")],
}

NASDAQ_URLS = [
    ("nasdaq", "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"),
    ("other", "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"),
]
FDR_KRX_CACHE = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
                 "refs/heads/master/data/listing/krx/{d}.csv")
US_EXCLUDE_NAME = r"\b(?:warrants?|rights?|units?|preferred|notes?|debentures?)\b"
# 공개 데이터(깃허브). 한국: FinanceData(FinanceDataReader 제작자)가 매일 올리는 한국거래소 전 종목 일별 시세.
# 미국 대체: yfinance로 매일 받아 올리는 S&P 500·나스닥 100 수정주가(약 550종목, 지수 포함).
KRX_MARCAP = "https://raw.githubusercontent.com/FinanceData/marcap/master/data/marcap-{y}.parquet"
KRX_DESC = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
            "refs/heads/master/data/listing/desc/{d}.csv")         # 상장법인 업종·주요제품(세부 업종용)
KRX_INDEX = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
             "refs/heads/master/data/index/year_{s}/{y}.csv")
US_MIRROR = "https://raw.githubusercontent.com/sungholee0221-ops/us-market-data/data/prices.parquet"
US_SYMBOLS = "https://raw.githubusercontent.com/rreichel3/US-Stock-Symbols/main/{ex}/{ex}_full_tickers.json"


# ─────────────────────────── 실행 환경: 화면 출력·로그 파일 ───────────────────────────
# 화면(검은 창)에는 진행 상황만 보여 주고, 라이브러리 경고·오류·상세 기록은 logs/app.log에 모읍니다.
# 화면 출력은 별도 스레드가 맡아서, 창이 멈춰도(윈도우에서 창을 클릭해 '선택' 상태가 되면 출력이 멈춤)
# 스캔과 서버는 계속 돌아갑니다.
_LOG_HOOKS: list = []        # 앱(trend_app.py)이 진행 메시지를 받아 가는 통로
_PROGRESS_HOOKS: list = []   # 단계·진행률을 받아 가는 통로
_FLOG = logging.getLogger("trend")
_RT: dict = {"printer": None, "log_path": None, "setup": False}


class _Printer(threading.Thread):
    """화면 출력 전용 스레드. 출력이 막혀도 호출한 쪽은 기다리지 않습니다."""

    def __init__(self, stream):
        super().__init__(daemon=True, name="console")
        self.stream = stream
        self.q: collections.deque = collections.deque(maxlen=20000)
        self.ev = threading.Event()
        self.idle = threading.Event()
        self.idle.set()

    def put(self, s: str) -> None:
        self.idle.clear()
        self.q.append(s)
        self.ev.set()

    def run(self) -> None:
        while True:
            self.ev.wait()
            self.ev.clear()
            while self.q:
                s = self.q.popleft()
                try:
                    self.stream.write(s + "\n")
                    self.stream.flush()
                except Exception:  # noqa: BLE001
                    pass
            self.idle.set()

    def wait_idle(self, timeout: float = 2.0) -> None:
        self.idle.wait(timeout)


class _LibStream(io.TextIOBase):
    """라이브러리가 print로 내보내는 글(오류 페이지 원문, 진행 막대 등)을 로그 파일로 돌립니다."""

    def __init__(self, name: str, orig, level: int):
        super().__init__()
        self._orig = orig
        self._lg = logging.getLogger("lib." + name)
        self._level = level
        self._buf = ""
        self._lock = threading.Lock()

    def writable(self):
        return True

    def write(self, s):
        s = s if isinstance(s, str) else str(s)
        with self._lock:
            self._buf += s.replace("\r", "\n")
            lines = self._buf.split("\n")
            self._buf = lines.pop()
        for line in lines:
            if line.strip():
                self._lg.log(self._level, line.rstrip()[:2000])
        return len(s)

    def flush(self):
        with self._lock:
            rest, self._buf = self._buf, ""
        if rest.strip():
            self._lg.log(self._level, rest.rstrip()[:2000])

    def isatty(self):
        return False

    @property
    def encoding(self):
        return "utf-8"

    def fileno(self):
        if self._orig is None:
            raise io.UnsupportedOperation("fileno")
        return self._orig.fileno()


class _Capture(logging.Handler):
    """yfinance 오류 메시지를 모아 두었다가 요약·요청 제한 감지에 씁니다(화면에는 내보내지 않음)."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.lines: collections.deque = collections.deque(maxlen=5000)
        self.count = 0

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
            self.count += 1
        except Exception:  # noqa: BLE001
            pass

    def since(self, n0: int) -> list:
        k = self.count - n0
        if k <= 0:
            return []
        return list(self.lines)[-min(k, len(self.lines)):]


_YF_CAPTURE = _Capture()


def _win_console() -> None:
    """윈도우 콘솔: UTF-8 출력, '빠른 편집 모드' 끄기(창을 클릭하면 프로그램이 멈추는 현상 방지)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetConsoleOutputCP(65001)
        k.SetConsoleCP(65001)
        h = k.GetStdHandle(-10)                 # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, (mode.value | 0x0080) & ~0x0040 & ~0x0020)   # EXTENDED_FLAGS, QUICK_EDIT·INSERT 끔
        k.SetConsoleTitleW("추세추종 터미널")
    except Exception:  # noqa: BLE001
        pass


def setup_runtime(log_dir, redirect: bool = True) -> Path:
    """로그 파일과 화면 출력을 준비합니다. 앱과 명령줄 스크리너가 시작할 때 한 번 부릅니다."""
    if _RT["setup"]:
        return _RT["log_path"]
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "app.log"
    _win_console()
    orig_out, orig_err = sys.__stdout__, sys.__stderr__
    for st in (orig_out, orig_err):
        try:
            st.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    if orig_out is not None:
        pr = _Printer(orig_out)
        pr.start()
        _RT["printer"] = pr
    logging.raiseExceptions = False
    fh = logging.handlers.RotatingFileHandler(path, maxBytes=3_000_000, backupCount=3, encoding="utf-8", delay=True)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
                                      "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(fh)
    root.setLevel(logging.INFO)
    _FLOG.setLevel(logging.INFO)
    logging.captureWarnings(True)
    warnings.simplefilter("default", FutureWarning)
    warnings.simplefilter("default", DeprecationWarning)
    yfl = logging.getLogger("yfinance")
    yfl.handlers = [fh, _YF_CAPTURE]
    yfl.propagate = False
    yfl.setLevel(logging.WARNING)
    for name in ("urllib3", "peewee", "curl_cffi", "requests", "charset_normalizer", "asyncio", "PIL", "fsspec"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if redirect:
        sys.stdout = _LibStream("stdout", orig_out, logging.INFO)
        sys.stderr = _LibStream("stderr", orig_err, logging.WARNING)

    def _hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        _FLOG.error("처리되지 않은 오류", exc_info=(exc_type, exc, tb))
        console(f"  ! 내부 오류가 기록됐습니다({exc_type.__name__}: {str(exc)[:120]}) → {path}")

    sys.excepthook = _hook
    threading.excepthook = lambda a: None if issubclass(a.exc_type, SystemExit) else _hook(a.exc_type, a.exc_value, a.exc_traceback)
    _RT.update(log_path=path, setup=True)
    _FLOG.info("=" * 60)
    _FLOG.info("시작 v%s · Python %s · pandas %s · numpy %s · %s", VERSION, sys.version.split()[0], pd.__version__,
               np.__version__, sys.platform)
    return path


def console(msg: str = "") -> None:
    """화면에만(로그 파일에는 같이) 씁니다."""
    s = str(msg)
    pr = _RT["printer"]
    if pr is not None:
        pr.put(s)
    elif _RT["setup"]:
        pass
    else:
        try:
            print(s, flush=True)
        except Exception:  # noqa: BLE001
            pass
    if _RT["setup"]:
        _FLOG.info(s)


def log(msg: str = "", screen: bool = True) -> None:
    """진행 메시지: 화면(검은 창) + 로그 파일 + 앱 화면(스캔 기록). screen=False면 검은 창에는 쓰지 않습니다."""
    if screen or not _RT.get("quiet_tables"):
        console(msg)
    elif _RT["setup"]:
        _FLOG.info(str(msg))
    for hook in list(_LOG_HOOKS):
        try:
            hook(str(msg))
        except Exception:  # noqa: BLE001
            pass


def progress(**kw) -> None:
    """단계·진행률 알림(앱 화면의 진행 막대용). 예: progress(stage='가격', done=300, total=6000)"""
    for hook in list(_PROGRESS_HOOKS):
        try:
            hook(kw)
        except Exception:  # noqa: BLE001
            pass


def flush_console(timeout: float = 2.0) -> None:
    pr = _RT["printer"]
    if pr is not None:
        pr.wait_idle(timeout)


def detail(msg: str, *args, level: int = logging.INFO) -> None:
    """로그 파일에만 남깁니다(문제 생겼을 때 원인 확인용)."""
    _FLOG.log(level, msg, *args)


def _need_yf():
    try:
        import yfinance as yf  # noqa: WPS433
    except ImportError as e:
        raise RuntimeError("yfinance가 설치돼 있지 않습니다. 이 폴더에서 pip install -r requirements.txt 를 실행하세요.") from e
    if not getattr(_need_yf, "_ready", False):
        _need_yf._ready = True
        try:   # 야후 시간대 캐시를 앱 폴더 안에 둡니다(사용자 폴더 권한·잠금 문제 방지)
            cdir = _RT.get("yf_cache")
            if cdir:
                Path(cdir).mkdir(parents=True, exist_ok=True)
                yf.set_tz_cache_location(str(cdir))
        except Exception:  # noqa: BLE001
            pass
    return yf


# ─────────────────────────── 네트워크·파일 도우미 ───────────────────────────
_FILE_LOCKS: dict = collections.defaultdict(threading.Lock)
_MISSING_URL: dict = {}      # 최근에 없던 주소(404) → 잠시 다시 묻지 않음


def http_get(url: str, timeout=(10, 60), retries: int = 2, label: str = "", deadline: float = 600.0,
             headers: dict | None = None) -> bytes:
    """주소의 내용을 받습니다. 연결·읽기 시간 제한, 재시도, 큰 파일 진행 표시. 없는 주소(404)는 바로 FileNotFoundError."""
    import requests
    hit = _MISSING_URL.get(url)
    if hit and time.time() - hit < 1200:
        raise FileNotFoundError(url)
    last: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.time()
        try:
            with requests.get(url, timeout=timeout, stream=True,
                              headers={"User-Agent": UA, **(headers or {})}) as r:
                if r.status_code == 404:
                    _MISSING_URL[url] = time.time()
                    raise FileNotFoundError(url)
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)
                buf, shown = bytearray(), time.time()
                for chunk in r.iter_content(1 << 16):
                    buf += chunk
                    now = time.time()
                    if now - t0 > deadline:
                        raise TimeoutError(f"{deadline:.0f}초 안에 다 받지 못함")
                    if label and now - shown > 3:
                        shown = now
                        mb = len(buf) / 1e6
                        log(f"    {label} {mb:,.0f}" + (f"/{total / 1e6:,.0f}MB" if total else "MB"))
                        progress(sub=label, done=len(buf), total=total or None)
                return bytes(buf)
        except FileNotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            detail("받기 실패(%d/%d) %s: %r", attempt + 1, retries + 1, url, e, level=logging.WARNING)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last if last else RuntimeError(url)


def read_csv_url(url: str, **kw) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(http_get(url, timeout=(8, 30), retries=1)), **kw)


def safe_replace(tmp: Path, path: Path, tries: int = 8) -> None:
    """임시 파일을 제자리로 옮깁니다. 윈도우에서 백신·엑셀이 잠깐 붙잡고 있으면 잠시 뒤 다시 시도합니다."""
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.25 * (i + 1))


def write_bytes_safe(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    tmp.write_bytes(data)
    try:
        safe_replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ─────────────────────────────── 설정 ───────────────────────────────
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="추세추종 스크리너 (오닐 CAN SLIM + 미너비니 트렌드 템플릿·VCP)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="예) python trend_screener.py --market kr --account 30000000 --risk 0.75",
    )
    g = p.add_argument_group("기본")
    g.add_argument("--market", choices=["us", "kr"], default="us", help="us=미국, kr=한국(코스피·코스닥)")
    g.add_argument("--account", type=float, default=50_000_000, help="계좌 총액(원). 기본 5천만 원")
    g.add_argument("--fx", type=float, default=None,
                   help="원/달러 환율. 미지정 시 자동 조회. 달러로 계산하려면 --fx 1 과 --account에 달러 금액")
    g = p.add_argument_group("위험·비중")
    g.add_argument("--risk", type=float, default=1.0, help="기본 1회 위험(계좌 대비 %%). 초보 0.5, 기본 1.0, 상한 2.5")
    g.add_argument("--phase", default="보통", choices=list(PHASE_MULT) + list(PHASE_ALIAS),
                   help="계좌 상태(점진적 노출): 확장 1.25 / 보통 1.0 / 방어 0.5 / 회복 0.25")
    g.add_argument("--max-stop", type=float, default=8.0, help="최대 손절폭(%%). 오닐 7~8, 미너비니 상한 10")
    g.add_argument("--min-stop", type=float, default=3.0,
                   help="최소 손절폭(%%). 이보다 촘촘하면 일상 변동에 걸리므로 넓힘")
    g.add_argument("--stop-buffer", type=float, default=0.5, help="마지막 수축 저점 아래 여유(%%)")
    g.add_argument("--no-pyramid", action="store_true", help="분할 매수(50/30/20) 대신 한 번에 매수로 계산")
    g.add_argument("--max-positions", type=int, default=6, help="최대 보유 종목 수")
    g.add_argument("--max-heat", type=float, default=6.0, help="모든 손절이 동시에 맞을 때 총 손실 한도(%%)")
    g.add_argument("--cap-us", type=float, default=25.0, help="미국 종목 1개 비중 상한(%%)")
    g.add_argument("--cap-kospi", type=float, default=20.0, help="코스피 종목 1개 비중 상한(%%)")
    g.add_argument("--cap-kosdaq", type=float, default=12.5, help="코스닥 종목 1개 비중 상한(%%)")
    g = p.add_argument_group("필터")
    g.add_argument("--min-price", type=float, default=10.0, help="미국: 최소 주가($)")
    g.add_argument("--min-avg-vol", type=float, default=300_000, help="미국: 50일 평균 거래량(주) 하한")
    g.add_argument("--min-value", type=float, default=50.0, help="한국: 50일 평균 거래대금 하한(억 원)")
    g.add_argument("--max-1m-gain", type=float, default=None,
                   help="최근 1개월 상승률이 이 값(%%)을 넘으면 매수 제외. 기본: 한국 35, 미국 사용 안 함")
    g.add_argument("--eps-min", type=float, default=None, help="분기 EPS 성장 기준(%%). 기본: 미국 25, 한국 20")
    g.add_argument("--rev-min", type=float, default=None, help="분기 매출 성장 기준(%%). 기본: 미국 25, 한국 15")
    g = p.add_argument_group("셋업 판정")
    g.add_argument("--buy-zone", type=float, default=5.0, help="피벗 위 매수 허용 범위(%%)")
    g.add_argument("--near-zone", type=float, default=5.0, help="피벗 아래 '임박'으로 볼 범위(%%)")
    g.add_argument("--piv-left", type=int, default=5, help="스윙 고점 판정: 왼쪽 봉 수")
    g.add_argument("--piv-right", type=int, default=3, help="스윙 고점 판정: 오른쪽 확인 봉 수")
    g.add_argument("--dry", type=float, default=0.8, help="거래량 수축 기준: 10일 평균 ÷ 50일 평균 이하")
    g.add_argument("--breakout-vol", type=float, default=40.0, help="돌파일 거래량 기준: 50일 평균 대비 +%%")
    g.add_argument("--ftd-pct", type=float, default=1.25, help="팔로스루 데이 최소 상승률(%%)")
    g.add_argument("--market-state", default=None, choices=list(MARKET_RULES),
                   help="시장 상태를 직접 지정(미지정 시 지수로 자동 판정)")
    g = p.add_argument_group("데이터")
    g.add_argument("--tickers", default=None,
                   help="직접 지정한 종목만(쉼표 목록 또는 파일). 이때 RS는 이 목록 안에서의 순위")
    g.add_argument("--limit", type=int, default=None, help="테스트용: 유니버스 앞쪽 N개만")
    g.add_argument("--no-fundamentals", action="store_true", help="실적 조회 생략(빠름)")
    g.add_argument("--fund-limit", type=int, default=60, help="실적을 조회할 상위 후보 수")
    g.add_argument("--source", choices=["auto", "yahoo", "public"], default="auto",
                   help="시세 출처. auto: 한국=한국거래소 공개 데이터, 미국=야후(실패 시 공개 미러). "
                        "public: 공개 데이터만(미국은 S&P 500·나스닥 100)")
    g.add_argument("--refresh", action="store_true", help="오늘 받은 캐시가 있어도 새로 다운로드")
    g.add_argument("--top", type=int, default=20, help="화면에 보여줄 종목 수")
    g.add_argument("--out", default="screener_output", help="결과 폴더")
    g.add_argument("--cache", default="screener_cache", help="가격 캐시 폴더")
    cfg = p.parse_args(argv)
    cfg.phase = PHASE_ALIAS.get(cfg.phase, cfg.phase)
    cfg.risk = float(np.clip(cfg.risk, 0.05, RISK_CEILING))
    if cfg.max_1m_gain is None:
        cfg.max_1m_gain = 35.0 if cfg.market == "kr" else 0.0
    if cfg.eps_min is None:
        cfg.eps_min = 25.0 if cfg.market == "us" else 20.0
    if cfg.rev_min is None:
        cfg.rev_min = 25.0 if cfg.market == "us" else 15.0
    return cfg


# ─────────────────────────────── 유니버스 ───────────────────────────────
def _short_err(e: Exception) -> str:
    """오류를 한 줄로(주소·긴 원문 없이)."""
    t = type(e).__name__
    m = str(e).split("\n")[0]
    if "Max retries" in m or "NameResolution" in m or "ConnectTimeout" in m or "ConnectionError" in t:
        return "인터넷 연결 실패"
    if "Read timed out" in m or "Timeout" in t:
        return "응답 시간 초과"
    if isinstance(e, FileNotFoundError):
        return "파일 없음"
    return f"{t}: {m[:90]}"


def get_universe_us() -> pd.DataFrame:
    parts = []
    for key, url in NASDAQ_URLS:
        try:
            txt = http_get(url, timeout=(8, 30), retries=1).decode("utf-8", "replace")
            df = pd.read_csv(io.StringIO(txt), sep="|", dtype=str).fillna("")
            first = df.columns[0]
            df = df[~df[first].astype(str).str.startswith("File Creation Time")]
            if key == "nasdaq":
                df = df[(df["Test Issue"] == "N") & (df["ETF"] == "N") & (df["Financial Status"].isin(["N", ""]))]
                df = df.rename(columns={"Symbol": "sym", "Security Name": "name"})
                df["exch"] = "NASDAQ"
            else:
                df = df[(df["Test Issue"] == "N") & (df["ETF"] == "N")]
                df = df.rename(columns={"ACT Symbol": "sym", "Security Name": "name"})
                df["exch"] = df["Exchange"].map({"N": "NYSE", "A": "AMEX", "P": "AMEX", "Z": "BATS"}).fillna("")
            parts.append(df[["sym", "name", "exch"]])
        except Exception as e:  # noqa: BLE001
            detail("나스닥 종목 목록(%s) 실패: %r", key, e, level=logging.WARNING)
    if len(parts) < 2:
        parts = []
        log("  · 나스닥 공시 파일 대신 공개 종목 목록(깃허브)을 씁니다")
        for ex, tv in (("nasdaq", "NASDAQ"), ("nyse", "NYSE"), ("amex", "AMEX")):
            try:
                import json as _json
                js = _json.loads(http_get(US_SYMBOLS.format(ex=ex), timeout=(8, 60), retries=1))
                parts.append(pd.DataFrame({"sym": [str(x.get("symbol", "")).strip().replace("/", ".") for x in js],
                                           "name": [str(x.get("name", "")) for x in js], "exch": tv}))
            except Exception as e:  # noqa: BLE001
                detail("공개 종목 목록(%s) 실패: %r", ex, e, level=logging.WARNING)
    if not parts:
        raise RuntimeError("미국 종목 목록을 받지 못했습니다(인터넷 연결 확인). --tickers로 직접 지정할 수도 있습니다.")
    u = pd.concat(parts, ignore_index=True).astype({"sym": str, "name": str, "exch": str})
    u["sym"] = u["sym"].str.strip()
    u = u[u["sym"] != ""]
    bad_sym = u["sym"].str.contains(r"[\$\^=\s/]") | (
        u["sym"].str.contains(".", regex=False) & ~u["sym"].str.fullmatch(r"[A-Z]+\.[A-C]"))
    bad_name = (u["name"].str.contains(US_EXCLUDE_NAME, case=False, regex=True)
                | u["name"].str.contains("%", regex=False))
    u = u[~bad_sym & ~bad_name].drop_duplicates("sym")
    u["yf"] = u["sym"].str.replace(".", "-", regex=False)
    u["tv"] = np.where(u["exch"] != "", u["exch"] + ":" + u["sym"], u["sym"])
    u["mkt"] = "US"
    return u.reset_index(drop=True)


def _normalize_krx_listing(df: pd.DataFrame) -> pd.DataFrame:
    cols = {c.lower(): c for c in df.columns}
    code_c = cols.get("code") or cols.get("종목코드") or cols.get("symbol")
    name_c = cols.get("name") or cols.get("회사명") or cols.get("종목명")
    out = pd.DataFrame({"sym": df[code_c].astype(str).str.strip().str.zfill(6), "name": df[name_c].astype(str)})
    if "MarketId" in df.columns:
        out["mkt"] = df["MarketId"].astype(str).map({"STK": "KOSPI", "KSQ": "KOSDAQ", "KNX": "KONEX"})
    elif "Market" in df.columns:
        m = df["Market"].astype(str).str.upper()
        out["mkt"] = np.where(m.str.contains("KOSDAQ"), "KOSDAQ", np.where(m.str.contains("KOSPI"), "KOSPI", "KONEX"))
    else:
        out["mkt"] = df["_mkt"].astype(str) if "_mkt" in df.columns else "KOSPI"
    out["dept"] = df["Dept"].astype(str) if "Dept" in df.columns else ""
    return out


def get_universe_kr() -> pd.DataFrame:
    """한국 종목 목록. FinanceDataReader가 쓰는 공개 캐시(깃허브)를 직접 받습니다(가장 빠르고 로그인 불필요).
    실패하면 한국거래소 KIND 상장법인 목록 → FinanceDataReader 순으로 시도합니다."""
    raw = None
    for i in range(0, 12):   # 1) 최근 영업일의 공개 캐시
        d = (dt.date.today() - dt.timedelta(days=i))
        if d.weekday() >= 5:
            continue
        try:
            raw = read_csv_url(FDR_KRX_CACHE.format(d=d.isoformat()), dtype={"Code": str, "MarketId": str, "Dept": str})
            if len(raw):
                break
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, FileNotFoundError):
                detail("한국 종목 목록 캐시(%s) 실패: %r", d, e, level=logging.WARNING)
            raw = None
    if raw is None or len(raw) == 0:  # 2) KIND 상장법인 목록
        try:
            import requests
            frames = []
            for mt, mk in (("stockMkt", "KOSPI"), ("kosdaqMkt", "KOSDAQ")):
                r = requests.get("https://kind.krx.co.kr/corpgeneral/corpList.do", timeout=(8, 30),
                                 params={"method": "download", "searchType": "13", "marketType": mt},
                                 headers={"User-Agent": UA})
                r.encoding = "euc-kr"
                t = pd.read_html(io.StringIO(r.text), header=0)[0]
                t["_mkt"] = mk
                frames.append(t)
            raw = pd.concat(frames, ignore_index=True)
            raw["MarketId"] = raw["_mkt"].map({"KOSPI": "STK", "KOSDAQ": "KSQ"})
            log("  · 한국거래소 KIND 상장법인 목록을 씁니다")
        except Exception as e:  # noqa: BLE001
            detail("KIND 목록 실패: %r", e, level=logging.WARNING)
            raw = None
    if raw is None or len(raw) == 0:  # 3) FinanceDataReader (실패하면 오류 페이지를 print하므로 화면 출력은 로그로 돌아감)
        try:
            import FinanceDataReader as fdr
            raw = fdr.StockListing("KRX")
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"한국 종목 목록을 받지 못했습니다({_short_err(e)}). 인터넷 연결을 확인하세요.") from e
    u = _normalize_krx_listing(raw)
    u = u[u["mkt"].isin(["KOSPI", "KOSDAQ"])]
    u = u[u["sym"].str[-1] == "0"]                       # 우선주(끝자리 5·7·9·K·L) 제외
    u = u[~u["name"].str.contains("스팩", regex=False)]
    u = u[~u["dept"].str.contains("관리종목|SPAC|투자주의환기", na=False)]
    u["yf"] = u["sym"] + np.where(u["mkt"] == "KOSPI", ".KS", ".KQ")
    u["tv"] = "KRX:" + u["sym"]
    u["exch"] = "KRX"
    return u.drop_duplicates("sym").reset_index(drop=True)[["sym", "name", "exch", "yf", "tv", "mkt"]]


def load_universe(market: str, cache_dir: Path) -> pd.DataFrame:
    """종목 목록(하루 한 번 받아 저장). 받기에 실패하면 가장 최근에 저장한 목록을 씁니다."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    today = dt.date.today()
    p = cache_dir / f"universe_{market}_{today:%Y%m%d}.parquet"
    if p.exists():
        try:
            return pd.read_parquet(p)
        except Exception as e:  # noqa: BLE001
            detail("종목 목록 캐시 읽기 실패, 다시 받음: %r", e, level=logging.WARNING)
    try:
        df = get_universe_us() if market == "us" else get_universe_kr()
        try:
            tmp = p.with_name(p.name + f".{os.getpid()}.part")
            df.to_parquet(tmp, index=False)
            safe_replace(tmp, p)
            for old in sorted(cache_dir.glob(f"universe_{market}_*.parquet"))[:-3]:
                old.unlink(missing_ok=True)
            for old in cache_dir.glob(f"universe_{market}_*.pkl"):
                old.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            detail("종목 목록 저장 실패: %r", e, level=logging.WARNING)
        return df
    except Exception as e:
        olds = sorted(cache_dir.glob(f"universe_{market}_*.parquet"))
        for old in reversed(olds):
            try:
                df = pd.read_parquet(old)
                log(f"  · 오늘 종목 목록을 받지 못해 {old.stem.split('_')[-1]} 목록을 씁니다({_short_err(e)})")
                return df
            except Exception:  # noqa: BLE001
                continue
        raise


def apply_ticker_filter(uni: pd.DataFrame, cfg) -> pd.DataFrame:
    if cfg.tickers:
        src = cfg.tickers
        if os.path.exists(src):
            src = Path(src).read_text(encoding="utf-8")
        wanted = [t.strip().upper() for t in re.split(r"[,\s]+", src) if t.strip()]
        wanted = [w.split(":")[-1] for w in wanted]
        if cfg.market == "kr":
            wanted = [w.split(".")[0].zfill(6) for w in wanted]
        sel = uni[uni["sym"].str.upper().isin(wanted)]
        missing = sorted(set(wanted) - set(sel["sym"].str.upper()))
        if missing:
            log(f"  · 목록에 없는 종목은 그대로 시도합니다: {', '.join(missing[:10])}")
            extra = pd.DataFrame({"sym": missing, "name": missing, "exch": "", "mkt": "US" if cfg.market == "us" else "KOSPI"})
            extra["yf"] = extra["sym"].str.replace(".", "-", regex=False) if cfg.market == "us" else extra["sym"] + ".KS"
            extra["tv"] = extra["sym"] if cfg.market == "us" else "KRX:" + extra["sym"]
            sel = pd.concat([sel, extra], ignore_index=True)
        uni = sel
        log(f"  · 직접 지정한 {len(uni)}개 종목만 분석합니다. RS 등급은 이 목록 안에서의 상대 순위입니다.")
    if cfg.limit:
        uni = uni.head(cfg.limit)
    return uni.reset_index(drop=True)


# ─────────────────────────────── 가격 데이터 ───────────────────────────────
def _split_fields(df: pd.DataFrame, part: list) -> dict:
    out = {}
    if isinstance(df.columns, pd.MultiIndex):
        lv0 = set(df.columns.get_level_values(0))
        if "Close" not in lv0:
            df = df.swaplevel(0, 1, axis=1)
            lv0 = set(df.columns.get_level_values(0))
        for f in FIELDS:
            out[f] = df[f] if f in lv0 else pd.DataFrame(index=df.index)
    else:
        for f in FIELDS:
            out[f] = df[[f]].rename(columns={f: part[0]}) if f in df.columns else pd.DataFrame(index=df.index)
    return out


_YF_PERMANENT = ("possibly delisted", "no price data", "no timezone", "Quote not found", "No data found",
                 "delisted", "YFTzMissingError", "YFPricesMissingError", "Not Found", "404", "YFInvalidPeriodError")
_YF_LIMIT = ("Too Many Requests", "Rate limit", "RateLimit", "rate-limit", " 429")


def _parse_yf_errors(lines: list) -> tuple:
    """yfinance 오류 메시지 → (영구 실패 종목, 일시 실패 종목, 요청 제한 여부)."""
    perm, temp, limited = set(), set(), False
    for ln in lines:
        m = re.match(r"^\s*\[(.*?)\]:\s*(.*)$", ln, re.S)
        if m:
            syms, msg = re.findall(r"'([^']+)'", m.group(1)), m.group(2)
        else:
            m2 = re.match(r"^\$?([A-Z0-9][A-Z0-9.\-^=]*):\s*(.*)$", ln, re.S)
            syms, msg = ([m2.group(1)] if m2 else []), ln
        lim = any(k in msg for k in _YF_LIMIT)
        limited = limited or lim
        if not syms:
            continue
        if lim:
            temp.update(syms)
        elif any(k in msg for k in _YF_PERMANENT):
            perm.update(syms)
        else:
            temp.update(syms)
    return perm, temp, limited


def _fmt_secs(x: float) -> str:
    x = max(0, int(x))
    return f"{x // 60}분 {x % 60:02d}초" if x >= 60 else f"{x}초"


def _concat_fields(acc: dict) -> dict:
    panel = {}
    for f in FIELDS:
        if acc[f]:
            x = pd.concat(acc[f], axis=1)
            x = x.loc[:, ~x.columns.duplicated()]
            panel[f] = x.sort_index()
        else:
            panel[f] = pd.DataFrame()
    return panel


def _yf_call(yf, part: list, start: str, threads: int):
    kw = dict(start=start, interval="1d", auto_adjust=True, progress=False, threads=max(1, min(threads, len(part))),
              group_by="column")
    try:
        try:
            return yf.download(part, multi_level_index=True, timeout=20, **kw)
        except TypeError:
            return yf.download(part, **kw)
    except Exception as e:  # noqa: BLE001
        detail("야후 다운로드 예외(%d개): %r", len(part), e, level=logging.WARNING)
        _YF_CAPTURE.lines.append(f"['{part[0]}']: {e!r}")
        _YF_CAPTURE.count += 1
        return None


def yf_download_ex(symbols: list, start: str, chunk: int = 200, pause: float = 1.0, label: str = "",
                   max_rounds: int = 3) -> tuple:
    """야후에서 여러 종목 일봉을 받습니다.
    · 요청 제한(429)이 오면 쉬었다가(15→30→60→90초) 동시 요청 수·묶음 크기를 줄여 천천히 이어 받고,
      제한이 풀리면 다시 속도를 올립니다. 5번 연속 제한이면 멈추고, 받지 못한 종목은 다음 스캔 때 이어 받습니다.
    · 상장폐지 등 '시세 없음' 종목은 다시 시도하지 않고, 시간 초과 등 일시 실패만 다시 받습니다.
    돌려주는 값: (시세 묶음, 야후에 시세가 없는 종목 집합)."""
    yf = _need_yf()
    symbols = list(dict.fromkeys(str(x) for x in symbols))
    acc = {f: [] for f in FIELDS}
    got, permanent = set(), set()
    max_thr = max(2, min(8, os.cpu_count() or 4))
    thr, size, gap = max_thr, chunk, pause
    consec, clean, stopped, t0 = 0, 0, False, time.time()
    pending, total_all = symbols[:], len(symbols)
    for rnd in range(1, max_rounds + 1):
        if not pending or stopped:
            break
        if rnd > 1:
            if label:
                log(f"  · 받지 못한 {len(pending):,}개 종목을 다시 받습니다({rnd}차)")
            time.sleep(3 * (rnd - 1))
            size, gap = min(size, 50), max(gap, 2.0)
        retry, empty, i, n_all = [], 0, 0, len(pending)
        while i < n_all:
            part = pending[i:i + size]
            i += len(part)
            n0 = _YF_CAPTURE.count
            df = _yf_call(yf, part, start, thr)
            perm, _temp, limited = _parse_yf_errors(_YF_CAPTURE.since(n0))
            ok = set()
            if df is not None and not df.empty:
                g = _split_fields(df, part)
                c = g["Close"]
                if not c.empty:
                    ok = set(c.columns[c.notna().sum() > 0])
                    for f in FIELDS:
                        if not g[f].empty:
                            acc[f].append(g[f][[x for x in g[f].columns if x in ok]])
            got |= ok
            permanent |= perm - ok
            retry += [x for x in part if x not in ok and x.upper() not in ok and x.upper() not in perm]
            if limited:
                consec += 1
                clean = 0
                if consec >= 5:
                    log("  ! 야후 요청 제한이 계속돼 여기까지만 받습니다. 30분~1시간 뒤 다시 스캔하면 나머지를 이어 받습니다.")
                    retry += pending[i:]
                    stopped = True
                    break
                thr, size, gap = max(2, thr // 2), max(50, size // 2), min(5.0, gap * 2)
                wait = (15, 30, 60, 90)[consec - 1]
                log(f"  · 야후가 잠시 요청을 제한했습니다. {wait}초 쉬었다가 더 천천히 이어 받습니다(정상 동작)")
                progress(note=f"야후 요청 제한: {wait}초 대기")
                time.sleep(wait)
            else:
                if ok:
                    consec, empty = 0, 0
                    clean += 1
                    if clean >= 3 and (thr < max_thr or size < chunk):     # 제한이 풀리면 조금씩 다시 빠르게
                        thr, size, gap, clean = min(max_thr, thr + 1), min(chunk, size + 25), max(pause, gap * 0.75), 0
                else:
                    empty += 1
                    if not got and empty >= 2 and n_all > size:
                        log("  ! 야후 파이낸스에서 시세를 받지 못하고 있습니다(접속 차단·일시 제한). 야후 조회를 멈춥니다.")
                        return _concat_fields(acc), permanent
            if label:
                done = len(got) + len(permanent) if rnd == 1 else i
                base = total_all if rnd == 1 else n_all
                el = time.time() - t0
                eta = el / max(done, 1) * (base - done) if rnd == 1 and done else 0
                tag = label if rnd == 1 else f"{label} 재시도"
                log(f"  {tag} {min(done, base):,}/{base:,}" + (f" · 남은 시간 약 {_fmt_secs(eta)}" if eta > 5 else ""))
                progress(done=min(done, base), total=base, note=tag)
            if i < n_all:
                time.sleep(gap)
        pending = list(dict.fromkeys(retry))
    if label and permanent:
        log(f"  · 야후에 시세가 없는 {len(permanent):,}개 종목(상장폐지·신규 상장·이름 변경 등)은 제외했습니다")
    if label and pending:
        log(f"  · 이번에 받지 못한 {len(pending):,}개 종목은 다음 스캔 때 이어 받습니다")
        detail("끝까지 받지 못한 종목 %d개: %s", len(pending), ",".join(pending[:80]))
    return _concat_fields(acc), permanent


def yf_download(symbols: list, start: str, chunk: int = 200, pause: float = 1.0, label: str = "") -> dict:
    return yf_download_ex(symbols, start, chunk=chunk, pause=pause, label=label)[0]


def _merge_panels(a: dict, b: dict) -> dict:
    out = {}
    for f in FIELDS:
        if a.get(f) is None or a[f].empty:
            out[f] = b.get(f, pd.DataFrame())
        elif b.get(f) is None or b[f].empty:
            out[f] = a[f]
        else:
            x = pd.concat([a[f], b[f].loc[:, ~b[f].columns.isin(a[f].columns)]], axis=1)
            out[f] = x.sort_index()
    return out


def _fdr_download(codes: list, start: str) -> dict:
    """한국 종목 마지막 대체 경로: FinanceDataReader(네이버 시세). 종목당 1회 요청이라 느립니다."""
    import FinanceDataReader as fdr
    acc = {f: {} for f in FIELDS}
    t0 = time.time()
    for n, code in enumerate(codes, 1):
        try:
            d = fdr.DataReader(code.split(".")[0], start)
            for f in FIELDS:
                if f in d.columns:
                    acc[f][code] = d[f]
        except Exception:  # noqa: BLE001
            pass
        if n % 100 == 0:
            log(f"  대체 경로 {n:,}/{len(codes):,}")
            progress(done=n, total=len(codes), note="네이버 시세")
        if time.time() - t0 > 900:
            log("  · 대체 경로가 너무 오래 걸려 여기까지만 씁니다")
            break
    return {f: pd.DataFrame(acc[f]).sort_index() for f in FIELDS}


_DL_FAIL: dict = {}


def session_close_epoch(market: str) -> float | None:
    """마지막 완성 거래일의 장 마감(데이터 확정) 시각. 이보다 먼저 받은 '올해/최신' 파일은 장중 것이라 다시 받습니다."""
    lc = last_complete_day(market)
    if lc is None:
        return None
    h, m = SESSION_END[market]
    local = dt.datetime.combine(lc, dt.time(h, m))
    if market == "kr":
        utc = local - dt.timedelta(hours=9)
    else:
        off = (_us_eastern_now(dt.datetime.combine(lc, dt.time(12), dt.timezone.utc)) - dt.datetime.combine(lc, dt.time(12))).total_seconds() / 3600
        utc = local - dt.timedelta(hours=off)
    return utc.replace(tzinfo=dt.timezone.utc).timestamp()


def _download(url: str, path: Path, max_age_hours: float | None = 6.0, label: str = "",
              fresh_after: float | None = None) -> Path:
    """파일을 받아 캐시 폴더에 둡니다. max_age_hours보다 새 파일이 있으면 그대로 씁니다(None = 있으면 항상 사용).
    fresh_after(유닉스 시각)보다 먼저 받은 파일은 장중 것으로 보고 다시 받습니다.
    받기에 실패하면 예전 파일을 씁니다(15분 동안은 다시 시도하지 않음)."""
    path = Path(path)
    with _FILE_LOCKS[str(path)]:
        if path.exists():
            mt = path.stat().st_mtime
            age = (time.time() - mt) / 3600
            if (max_age_hours is None or age < max_age_hours) and not (fresh_after and mt < fresh_after):
                return path
            if time.time() - _DL_FAIL.get(str(path), 0) < 900:
                return path
        try:
            data = http_get(url, timeout=(10, 60), retries=2, label=label)
            write_bytes_safe(path, data)
        except Exception as e:  # noqa: BLE001
            if path.exists():
                _DL_FAIL[str(path)] = time.time()
                log(f"  · 새 파일을 받지 못해 저장된 파일({dt.datetime.fromtimestamp(path.stat().st_mtime):%m-%d %H:%M})을 씁니다"
                    f": {_short_err(e)}")
            else:
                raise
    return path


def _empty_panel() -> dict:
    return {f: pd.DataFrame() for f in FIELDS}


_MEMO: dict = {}
_MEMO_LOCK = threading.RLock()
KRX_COLS = ["Date", "Code", "Open", "High", "Low", "Close", "Volume", "Stocks"]


def _krx_day(day: dt.date, cache_dir: Path):
    """공개 데이터셋에 아직 안 올라온 최근 거래일 하루치(FinanceDataReader 일별 캐시). 지난 날짜는 디스크에 보관."""
    p = Path(cache_dir) / "krx_days" / f"{day.isoformat()}.csv"
    try:
        if p.exists():
            x = pd.read_csv(p, dtype={"Code": str})
        else:
            data = http_get(FDR_KRX_CACHE.format(d=day.isoformat()), timeout=(6, 25), retries=0)
            x = pd.read_csv(io.BytesIO(data), dtype={"Code": str})
            if day < dt.date.today():
                write_bytes_safe(p, data)
        if not set(KRX_COLS[1:]).issubset(x.columns) or x.empty:
            return None
        # 장 시작 전에는 가격이 '-'(빈 값)이고 상장주식수만 든 파일이 올라옵니다 → 거래일로 치지 않음
        for f in ("Open", "High", "Low", "Close", "Volume"):
            x[f] = pd.to_numeric(x[f], errors="coerce")
        ok = (x["Close"] > 0).sum()
        if ok < 0.5 * len(x) or ok < 300:
            if p.exists():
                p.unlink(missing_ok=True)
            return None
        x["Date"] = pd.Timestamp(day)
        return x[KRX_COLS]
    except Exception:  # noqa: BLE001
        return None


def _wide(x: pd.DataFrame) -> dict:
    """한 덩어리(긴 표: 날짜·종목·값)를 필드별 넓은 표(날짜 × 종목)로. pivot보다 메모리를 훨씬 적게 씁니다."""
    x = x[x["Code"].notna()]
    code = x["Code"].astype(str).str.zfill(6).to_numpy()
    date = pd.to_datetime(x["Date"]).to_numpy()
    keep = ~pd.DataFrame({"d": date, "c": code}).duplicated(keep="last").to_numpy()
    code, date = code[keep], date[keep]
    di, du = pd.factorize(date, sort=True)
    ci, cu = pd.factorize(code, sort=True)
    out = {}
    for f in KRX_COLS[2:]:
        m = np.full((len(du), len(cu)), np.nan)
        m[di, ci] = pd.to_numeric(x[f], errors="coerce").to_numpy(dtype=float)[keep]
        out[f] = pd.DataFrame(m, index=pd.DatetimeIndex(du, name="Date"), columns=pd.Index(cu, name="Code"))
    return out


def _market_holes(C: pd.DataFrame) -> pd.Series:
    """전 종목 표에서 가격이 거의 없는 날짜(시장 전체 구멍). clean_panel 과 같은 기준(최근 20일 중앙값의 20% 미만)."""
    cnt = C.notna().sum(axis=1)
    ref = cnt.rolling(20, min_periods=5).median().shift(1)
    return (cnt < 0.2 * ref) | (cnt == 0)


def _krx_full(cache_dir: Path, start_year: int | None = None) -> dict | None:
    """한국거래소 전 종목 보정 시세(모든 종목). 파일·추가 일자가 바뀌지 않으면 메모리에 둔 결과를 다시 씁니다."""
    cache_dir = Path(cache_dir)
    today = dt.date.today()
    y0 = start_year or (today - dt.timedelta(days=760)).year
    with _MEMO_LOCK:
        files = []
        for y in range(y0, today.year + 1):
            p = cache_dir / f"krx_{y}.parquet"
            try:
                _download(KRX_MARCAP.format(y=y), p, max_age_hours=6 if y == today.year else None,
                          label=f"한국 {y}년 시세 파일", fresh_after=session_close_epoch("kr") if y == today.year else None)
                files.append(p)
            except FileNotFoundError:
                if not (y == today.year and today.timetuple().tm_yday <= 20):
                    log(f"  ! {y}년 한국거래소 데이터 파일이 아직 없습니다")
            except Exception as e:  # noqa: BLE001
                log(f"  ! {y}년 한국거래소 데이터를 받지 못했습니다: {_short_err(e)}")
        if not files:
            return None
        sig = tuple((p.name, int(p.stat().st_mtime)) for p in files)
        hit = _MEMO.get("krx")
        if hit and hit["sig"] == sig:
            last = hit["base_last"]
        else:
            last = None
            for p in files:
                try:
                    import pyarrow.parquet as pq
                    t = pq.read_table(p, columns=["Date"]).column(0).to_pandas()
                    mx = pd.to_datetime(t).max()
                    last = mx if last is None or mx > last else last
                except Exception:  # noqa: BLE001
                    last = None
                    break
            last = last.date() if last is not None else today - dt.timedelta(days=10)
        extra, day = [], last + dt.timedelta(days=1)
        while day <= today:
            if day.weekday() < 5:
                x = _krx_day(day, cache_dir)
                if x is not None:
                    extra.append(x)
            day += dt.timedelta(days=1)
        # 날짜만이 아니라 내용(거래량 합계)도 서명에 넣어, 장중에 받은 오늘치가 마감 뒤 바뀌면 다시 계산
        ex_sig = tuple((str(x["Date"].iloc[0].date()), float(pd.to_numeric(x["Volume"], errors="coerce").sum())) for x in extra)
        if hit and hit["sig"] == sig and hit["ex_sig"] == ex_sig:
            return hit["panel"]
        pieces = [_wide(pd.read_parquet(p, columns=KRX_COLS)) for p in files] + [_wide(x) for x in extra]
        pv = {}
        for f in KRX_COLS[2:]:
            w = pd.concat([pc[f] for pc in pieces], axis=0, join="outer", sort=True)
            pv[f] = w[~w.index.duplicated(keep="last")].sort_index().astype(float)
        del pieces
        C = pv["Close"].where(pv["Close"] > 0)
        holes = _market_holes(C)
        if holes.any():       # 원천 파일에 가격이 거의 없는 날(예: 2026-12-03 장 전 모양 그대로): 스캔·차트 모두에서 같은 방식으로 뺌
            detail("한국 시세 원천에 가격이 비어 뺀 날짜: %s", ", ".join(f"{d:%Y-%m-%d}" for d in C.index[holes.values]))
            pv = {f: v.loc[~holes.values] for f, v in pv.items()}
            C = C.loc[~holes.values]
        S = pv["Stocks"].where(pv["Stocks"] > 0).ffill()
        rs, rc = S / S.shift(1), C / C.shift(1)
        event = ((rc > 1.32) | (rc < 0.68)) & ((rs > 1.25) | (rs < 0.8))   # ±30% 가격제한폭 밖 + 주식수 변화
        ev = (1 / rs).where(event, 1.0).fillna(1.0)
        mult = ev.iloc[::-1].cumprod().iloc[::-1].shift(-1).fillna(1.0)
        out = {"Close": C * mult}
        for f in ("Open", "High", "Low"):
            out[f] = pv[f].where(pv[f] > 0).fillna(C) * mult
        out["Volume"] = pv["Volume"] / mult
        out = {f: out[f].sort_index() for f in FIELDS}
        out["_events"] = event
        _MEMO["krx"] = {"sig": sig, "ex_sig": ex_sig, "base_last": last, "panel": out}
        detail("한국 시세 묶음 계산: %d일 × %d종목 (추가 %d일)", len(C), C.shape[1], len(extra))
        return out


def _krx_src_sig(cache_dir: Path) -> str | None:
    """한국 원천 시세의 내용 서명(연도 파일 크기 + 추가 일자별 거래량 합). 지난 날짜가 정정되면 바뀝니다.
    가격 캐시를 만든 뒤 원천이 바뀌었으면 스캔도 새로 계산해야 차트(항상 최신 원천)와 숫자가 같습니다."""
    try:
        if _krx_full(cache_dir) is None:
            return None
        hit = _MEMO.get("krx") or {}
        sizes = tuple((n, (Path(cache_dir) / n).stat().st_size) for n, _ in hit.get("sig", ()))
        return repr((sizes, hit.get("ex_sig")))
    except Exception as e:  # noqa: BLE001
        detail("한국 원천 서명 계산 실패: %r", e)
        return None


def krx_panel(yf_syms: list, start: str, cache_dir: Path, quiet: bool = False) -> dict:
    """한국거래소 전 종목 일별 시세(FinanceData 공개 데이터셋). 액면분할·병합·감자는 상장주식수 변화로 보정합니다."""
    full = _krx_full(cache_dir, min(pd.Timestamp(start).year, (dt.date.today() - dt.timedelta(days=760)).year))
    if full is None:
        return _empty_panel()
    codes = {str(s).split(".")[0]: s for s in yf_syms}
    have = [c for c in codes if c in full["Close"].columns]
    if not have:
        return _empty_panel()
    st = pd.Timestamp(start)
    out = {f: full[f].loc[full[f].index >= st, have].rename(columns=codes) for f in FIELDS}
    if not quiet:
        n_ev = int(full["_events"].loc[full["_events"].index >= st, have].values.sum())
        if n_ev:
            log(f"  · 액면분할·병합 등 {n_ev}건을 주가에 반영했습니다")
    return out


def krx_index(key: str, start: str, cache_dir: Path):
    """코스피(ks11)·코스닥(kq11) 일별 지수(FinanceData 공개 데이터)."""
    start_ts = pd.Timestamp(start)
    frames = []
    today = dt.date.today()
    for y in range(start_ts.year, today.year + 1):
        p = Path(cache_dir) / f"idx_{key}_{y}.csv"
        try:
            _download(KRX_INDEX.format(s=key, y=y), p, max_age_hours=6 if y == today.year else None,
                      fresh_after=session_close_epoch("kr") if y == today.year else None)
            frames.append(pd.read_csv(p, index_col="Date", parse_dates=True))
        except Exception:  # noqa: BLE001
            continue
    if not frames:
        return None
    df = pd.concat(frames).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df.loc[start_ts:, [c for c in FIELDS if c in df.columns]]


def fill_index_tail(df: pd.DataFrame, ysym: str, until) -> pd.DataFrame:
    """한국 지수 파일이 저녁에 하루 늦게 올라올 때, 마지막 날 뒤(until 까지)를 야후 지수로 채웁니다.
    야후 지수 거래량은 단위가 달라(천 주) 그대로 붙이면 '전일보다 거래량 증가'가 늘 거짓이 되어 분산일·팔로스루 데이를
    놓칩니다 → 두 자료가 겹치는 날들의 비율(중앙값)로 맞춰서 붙이고, 비율을 못 구하면 거래량을 비워 둡니다."""
    if df is None or df.empty or until is None or df.index[-1] >= pd.Timestamp(until):
        return df
    last = df.index[-1]
    p, _ = yf_download_ex([ysym], str((last - pd.Timedelta(days=40)).date()), chunk=1)
    y = pd.DataFrame({f: p[f][ysym] for f in FIELDS if f in p and ysym in p[f].columns})
    if "Close" not in y.columns:
        return df
    y.index = pd.to_datetime(y.index).tz_localize(None).normalize()
    y = y[y["Close"].notna() & ~y.index.duplicated(keep="last")].sort_index()
    add = y[(y.index > last) & (y.index <= pd.Timestamp(until))].copy()
    if add.empty:
        return df
    if "Volume" in df.columns:
        k = np.nan
        if "Volume" in add.columns:
            a, b = df["Volume"].astype(float), y["Volume"].astype(float)
            r = (a[a > 0] / b[b > 0]).dropna()
            k = float(r.median()) if len(r) >= 5 else np.nan
            add["Volume"] = add["Volume"].astype(float).where(lambda v: v > 0) * k
        log(f"  · {ysym} 지수 {', '.join(f'{d:%m-%d}' for d in add.index)} 보충(야후, 거래량 배율 {k:,.4g})")
    return pd.concat([df, add[[c for c in df.columns if c in add.columns]]])


def _us_mirror(cache_dir: Path) -> pd.DataFrame:
    p = Path(cache_dir) / "us_mirror.parquet"
    _download(US_MIRROR, p, max_age_hours=6, label="미국 공개 미러", fresh_after=session_close_epoch("us"))
    with _MEMO_LOCK:
        sig = int(p.stat().st_mtime)
        hit = _MEMO.get("usm")
        if hit and hit[0] == sig:
            return hit[1]
        d = pd.read_parquet(p)
        d["date"] = pd.to_datetime(d["date"])
        d["ticker"] = d["ticker"].astype(str)
        d = d.drop_duplicates(["date", "ticker"], keep="last")
        _MEMO["usm"] = (sig, d)
        return d


def us_mirror_panel(symbols: list, start: str, cache_dir: Path) -> dict:
    """미국 대체 데이터: S&P 500·나스닥 100(+지수) 수정주가 2년치(깃허브 공개 미러, 원천은 야후)."""
    d = _us_mirror(cache_dir)
    d = d[(d["date"] >= pd.Timestamp(start)) & d["ticker"].isin(set(map(str, symbols)))]
    if d.empty:
        return _empty_panel()
    return {F: d.pivot(index="date", columns="ticker", values=f).astype(float).sort_index()
            for F, f in (("Open", "open"), ("High", "high"), ("Low", "low"), ("Close", "close"), ("Volume", "volume"))}


def _got(panel: dict) -> set:
    c = panel.get("Close") if panel else None
    return set() if c is None or c.empty else set(c.columns[c.notna().sum() > 30])


# ── 완성된 일봉만 쓰기 ──
# 장이 끝나기 전의 오늘 봉은 거래량이 덜 찼고(거래량 마름·돌파 거래량 판단이 틀어짐), 장 시작 전에는
# 가격 없이 날짜만 있는 줄이 섞이기도 합니다(스캔은 앞 값으로 채우고 차트는 버려서 서로 달라짐).
# 그래서 스캔·차트·지수 모두 '마지막 완성 거래일'까지만 씁니다.
SESSION_END = {"kr": (15, 45), "us": (16, 15)}       # 현지 시각, 이 시각이 지나야 오늘 봉을 완성으로 봄


def _us_eastern_now(now_utc: dt.datetime | None = None) -> dt.datetime:
    """미국 동부 시각(서머타임: 3월 둘째 일요일 ~ 11월 첫째 일요일). tzdata 없이 계산."""
    u = now_utc or dt.datetime.now(dt.timezone.utc)
    y = u.year

    def nth_sunday(month, n):
        d = dt.date(y, month, 1)
        d += dt.timedelta(days=(6 - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)
    start = dt.datetime.combine(nth_sunday(3, 2), dt.time(7), dt.timezone.utc)    # 02:00 EST = 07:00 UTC
    end = dt.datetime.combine(nth_sunday(11, 1), dt.time(6), dt.timezone.utc)     # 02:00 EDT = 06:00 UTC
    off = -4 if start <= u < end else -5
    return (u + dt.timedelta(hours=off)).replace(tzinfo=None)


def market_now(market: str, now_utc: dt.datetime | None = None) -> dt.datetime:
    u = now_utc or dt.datetime.now(dt.timezone.utc)
    if market == "us":
        return _us_eastern_now(u)
    if market == "kr":
        return (u + dt.timedelta(hours=9)).replace(tzinfo=None)
    return u.replace(tzinfo=None)


def last_complete_day(market: str, now_utc: dt.datetime | None = None) -> dt.date | None:
    """오늘 봉을 써도 되면 오늘, 아니면 어제까지(None = 제한 없음)."""
    if market not in SESSION_END:
        return None
    n = market_now(market, now_utc)
    h, m = SESSION_END[market]
    d = n.date() if (n.hour, n.minute) >= (h, m) else n.date() - dt.timedelta(days=1)
    while d.weekday() >= 5:          # 주말이면 직전 금요일(휴장일은 시세가 없어 자연히 빠짐)
        d -= dt.timedelta(days=1)
    return d


_PARTIAL: dict = {}          # {시장: {종목: 장중 봉}} — 분석에선 빼지만 차트엔 '장중'으로 그려 줌


def partial_bar(market: str, sym: str):
    return (_PARTIAL.get(market) or {}).get(str(sym))


def _stash_partial(panel: dict, market: str, rows) -> None:
    """뺀 장중 봉(마지막 날 하나)을 종목별로 보관."""
    C = panel["Close"]
    d = C.index[rows][-1]
    c = C.loc[d]
    c = c[c.notna() & (c > 0)]
    if c.empty:
        return
    box = _PARTIAL.setdefault(market, {})
    get = lambda f, s: panel[f].at[d, s] if (f in panel and s in panel[f].columns) else np.nan  # noqa: E731
    for sym, close in c.items():
        o, h, lo, v = (get(f, sym) for f in ("Open", "High", "Low", "Volume"))
        box[str(sym)] = {"date": pd.Timestamp(d).strftime("%Y-%m-%d"), "close": float(close),
                         "open": float(o) if o == o else float(close), "high": float(h) if h == h else float(close),
                         "low": float(lo) if lo == lo else float(close), "volume": float(v) if v == v else 0.0}


def clean_panel(panel: dict, market: str, now_utc: dt.datetime | None = None) -> dict:
    """가격이 거의 없는 날짜(장 전 빈 줄 등)와 아직 장이 안 끝난 오늘 봉을 뺍니다."""
    if not panel or panel.get("Close") is None or panel["Close"].empty:
        return panel
    C = panel["Close"]
    keep = pd.Series(True, index=C.index)
    if C.shape[1] >= 20:
        cnt = C.notna().sum(axis=1)
        ref = cnt.rolling(20, min_periods=5).median().shift(1)
        keep &= ~(cnt < 0.2 * ref)
    lc = last_complete_day(market, now_utc)
    if lc is not None:
        late = (pd.to_datetime(C.index).normalize() > pd.Timestamp(lc)) & keep.values
        if late.any():
            try:
                _stash_partial(panel, market, np.asarray(late))
            except Exception as e:  # noqa: BLE001
                detail("장중 봉 보관 실패: %r", e)
        keep &= ~late
    if keep.all():
        return panel
    out = {k: (v.loc[keep.values] if isinstance(v, pd.DataFrame) and len(v.index) == len(keep) and v.index.equals(C.index) else v)
           for k, v in panel.items()}
    return out


def cache_stamp(market: str) -> str:
    """오늘 받은 가격 캐시를 다시 써도 되는지 가르는 표시: 마지막 완성 거래일이 바뀌면(장이 끝나면) 새로 받습니다.
    예) 09:30에 받은 한국 시세(장중)를 16:40 스캔이 그대로 쓰면 오늘 종가가 아니라 아침 시세로 분석하게 됨."""
    lc = last_complete_day(market)
    return lc.isoformat() if lc else dt.date.today().isoformat()


def clean_df(df: pd.DataFrame, market: str, now_utc: dt.datetime | None = None) -> pd.DataFrame:
    """한 종목·지수 표(열 = OHLCV)용."""
    if df is None or df.empty:
        return df
    lc = last_complete_day(market, now_utc)
    if lc is not None:
        df = df[pd.to_datetime(df.index).normalize() <= pd.Timestamp(lc)]
    return df[df["Close"].notna()] if "Close" in df else df


def load_symbol_history(market: str, yf_sym: str, start: str, cache_dir: Path, source: str = "auto") -> dict:
    """한 종목 시세(앱 차트용). 스캔과 같은 출처 순서를 씁니다."""
    return clean_panel(_load_symbol_history(market, yf_sym, start, cache_dir, source), market)


def _load_symbol_history(market: str, yf_sym: str, start: str, cache_dir: Path, source: str = "auto") -> dict:
    order = (["public", "yahoo"] if market == "kr" else ["yahoo", "public"]) if source == "auto" else [source]
    for src in order:
        try:
            if src == "public":
                p = (krx_panel([yf_sym], start, cache_dir, quiet=True) if market == "kr"
                     else us_mirror_panel([yf_sym], start, cache_dir))
                if market == "kr" and source == "auto" and yf_sym in _got(p):
                    p = _fill_recent_kr(p, [yf_sym], cache_dir, quiet=True)[0]     # 스캔과 같은 보충(차트·스캔 일치)
            else:
                p = yf_download([yf_sym], start, chunk=1)
            if yf_sym in _got(p):
                return p
        except Exception as e:  # noqa: BLE001
            detail("한 종목 시세(%s, %s) 실패: %r", yf_sym, src, e, level=logging.WARNING)
            continue
    return _empty_panel()


def load_prices(uni: pd.DataFrame, cfg, cache_dir: Path) -> dict:
    raw = _load_prices(uni, cfg, cache_dir)
    panel = clean_panel(raw, cfg.market)
    try:        # 최근 날짜가 빠졌으면 왜 빠졌는지(시세가 있는 종목 수) 남김
        rc, pc = raw.get("Close"), panel.get("Close")
        if rc is not None and not rc.empty:
            lc = last_complete_day(cfg.market)          # 장중(아직 안 끝난) 봉은 원래 빼므로 제외
            gone = [d for d in rc.index[-4:] if d not in pc.index and (lc is None or pd.Timestamp(d).date() <= lc)]
            if gone:
                cnt = rc.notna().sum(axis=1)
                log("  · 분석에서 뺀 최근 날짜: " + ", ".join(f"{pd.Timestamp(d):%m-%d}(시세 {int(cnt[d]):,}개 종목)" for d in gone)
                    + f" · 마지막 완성 거래일 {lc}")
    except Exception as e:  # noqa: BLE001
        detail("최근 날짜 점검 실패: %r", e)
    _log_coverage(panel, uni["yf"].astype(str).tolist())
    return panel


def _yahoo_has_days(syms: list, days: list) -> bool:
    """야후가 그 날짜 시세를 실제로 주는지 몇 종목으로 먼저 확인(막혀 있거나 아직 없으면 수천 종목을 헛되이 받지 않게)."""
    sample = list(dict.fromkeys(syms))[:8]
    if not sample:
        return False
    try:
        st0 = (pd.Timestamp(days[0]) - pd.Timedelta(days=7)).date().isoformat()
        p, _ = yf_download_ex(sample, st0, chunk=8, max_rounds=1)
        c = p.get("Close")
        if c is None or c.empty:
            return False
        c = c.copy()
        c.index = pd.to_datetime(c.index).normalize()
        return bool(c.reindex([pd.Timestamp(d).normalize() for d in days]).notna().any(axis=1).all())
    except Exception as e:  # noqa: BLE001
        detail("야후 확인 실패: %r", e)
        return False


def _fill_partial_days(panel: dict, syms: list, market: str, quiet: bool = False) -> tuple:
    """최근 거래일 시세가 일부 종목만 온 경우(예: 야후가 12-03 봉을 5,513개 중 477개 종목에만 준 일) 빠진 종목만 다시 받아 그 날을 채웁니다.
    돌려주는 값: (시세 묶음, 끝내 덜 채워졌는지)."""
    C = panel.get("Close")
    if C is None or C.empty or C.shape[1] < 20 or len(C) < 6:
        return panel, False
    cnt = C.notna().sum(axis=1)
    ref = float(cnt.iloc[-26:-1].median())
    lc = last_complete_day(market)
    idx = pd.to_datetime(C.index).normalize()
    days = [C.index[i] for i in range(len(C) - 5, len(C))
            if (lc is None or idx[i].date() <= lc) and 0 < cnt.iloc[i] < 0.8 * ref]
    if not days:
        return panel, False
    before = C.loc[C.index < days[0]].tail(3)
    base = before.columns[before.notna().any()]
    sub = C.loc[days, base]
    miss = [str(c) for c in base if sub[c].isna().any()]
    if not miss:
        return panel, False
    say = (lambda msg: detail("%s", msg.strip())) if quiet else log
    names = ", ".join(f"{pd.Timestamp(d):%m-%d}" for d in days)
    if not _yahoo_has_days(miss, days):
        say(f"  · {names} 시세가 일부 종목({int(cnt[days[0]]):,}/{int(ref):,})에만 왔고 야후도 아직 그 날 시세가 없어 다음 스캔 때 다시 시도합니다")
        return panel, True
    say(f"  · {names} 시세가 일부 종목({int(cnt[days[0]]):,}/{int(ref):,})에만 와서 나머지 {len(miss):,}개 종목을 다시 받습니다")
    try:
        st0 = (pd.Timestamp(days[0]) - pd.Timedelta(days=7)).date().isoformat()
        more = yf_download(miss, st0, chunk=1) if quiet else yf_download_ex(miss, st0, label="빠진 날 다시 받기")[0]
    except Exception as e:  # noqa: BLE001
        detail("빠진 날 다시 받기 실패: %r", e, level=logging.WARNING)
        more = {}
    out = dict(panel)
    for f in FIELDS:
        a, b = panel.get(f), (more or {}).get(f)
        if a is None or a.empty or b is None or b.empty:
            continue
        b = b.copy()
        b.index = pd.to_datetime(b.index).normalize()
        b = b.loc[~b.index.duplicated(keep="last")]
        a = a.copy()
        cols = [c for c in b.columns if c in a.columns]
        for d in days:
            dn = pd.Timestamp(d).normalize()
            if dn in b.index and cols:
                a.loc[d, cols] = a.loc[d, cols].where(a.loc[d, cols].notna(), b.loc[dn, cols])
        out[f] = a
    c2 = out["Close"].loc[days].notna().sum(axis=1)
    bad = bool((c2 < 0.8 * ref).any())
    say(f"    → {names} 시세 {', '.join(f'{int(x):,}' for x in c2)}개 종목" + (" (아직 덜 와서 30분 뒤 다시 시도)" if bad else ""))
    return out, bad


def _fill_recent(panel: dict, syms: list, market: str, cache_dir: Path, src: str = "auto", quiet: bool = False) -> tuple:
    """최근 거래일 시세 보충: 한국은 공개 데이터셋에 통째로 빠진 날(지수엔 있음)을, 두 시장 모두 일부 종목만 온 날을 야후로 채움."""
    bad = False
    try:
        if market == "kr" and src == "auto":
            panel, b1 = _fill_recent_kr(panel, syms, cache_dir, quiet=quiet)
            bad = bad or b1
        if src in ("auto", "yahoo"):
            panel, b2 = _fill_partial_days(panel, syms, market, quiet=quiet)
            bad = bad or b2
    except Exception as e:  # noqa: BLE001
        detail("최근 시세 보충 실패: %r", e, level=logging.WARNING)
    return panel, bad


def _kr_days_beyond_index(after: pd.Timestamp, lc) -> tuple:
    """지수 파일(FinanceData)도 늦게 올라오는 날을 위해: `after` 다음 평일부터 마지막 완성 거래일까지 중
    실제로 장이 열린 날을 야후 코스피(^KS11)로 확인합니다. 돌려주는 값: (거래일 목록, 확인하지 못했는지).
    같은 판단을 스캔과 차트가 함께 쓰도록 10분 동안 기억합니다."""
    if lc is None:
        return [], False
    cand = [d.normalize() for d in pd.bdate_range(pd.Timestamp(after) + pd.Timedelta(days=1), pd.Timestamp(lc))]
    if not cand:
        return [], False
    key = ("krdays", cand[0], cand[-1])
    with _MEMO_LOCK:
        hit = _MEMO.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1], hit[2]
    days, unknown = [], True
    try:
        p, _ = yf_download_ex(["^KS11"], (cand[0] - pd.Timedelta(days=7)).date().isoformat(), chunk=1, max_rounds=1)
        c = p.get("Close")
        if c is not None and not c.empty:
            got = set(pd.to_datetime(c.dropna(how="all").index).normalize())
            days, unknown = [d for d in cand if d in got], False
    except Exception as e:  # noqa: BLE001
        detail("야후 코스피(거래일 확인) 실패: %r", e)
    with _MEMO_LOCK:
        _MEMO[key] = (time.time(), days, unknown)
    return days, unknown


def _fill_recent_kr(panel: dict, syms: list, cache_dir: Path, quiet: bool = False) -> tuple:
    """공개 데이터셋(FinanceData)에 최근 거래일 종목 시세가 비어 있으면(지수에는 그 날이 있음) 그 날짜만 야후로 채웁니다.
    예) 2026-12-03 종목 파일이 장 시작 전 모양('-' 가격) 그대로 남아 분석 기준일이 하루 늦어졌던 일.
    돌려주는 값: (시세 묶음, 끝내 채우지 못했는지)."""
    C = panel.get("Close")
    if C is None or C.empty:
        return panel, False
    filled = C.notna().sum(axis=1) > 0.5 * C.shape[1]
    if not filled.any():
        return panel, False
    have_last = pd.Timestamp(C.index[filled.values][-1]).normalize()
    have = set(pd.to_datetime(C.index[filled.values]).normalize())
    lc = last_complete_day("kr")
    win0 = have_last - pd.Timedelta(days=21)          # 최근 3주 안의 빠진 거래일(중간 구멍 포함)
    try:
        ix = krx_index("ks11", win0.date().isoformat(), cache_dir)
    except Exception as e:  # noqa: BLE001
        detail("코스피 지수(거래일 확인) 실패: %r", e)
        ix = None
    ix_days = set() if ix is None or ix.empty else set(pd.to_datetime(ix.index).normalize())
    days = {d for d in ix_days if d > win0 and d not in have and (lc is None or d.date() <= lc)}
    # 지수 파일도 늦은 날(예: 2026-12-04 저녁 — 종목·지수 파일 모두 12-03까지): 오늘 시세가 빠진 줄도 모르고
    # '완전한 데이터'로 캐시되던 문제. 지수 파일 마지막 날 뒤의 평일을 야후 코스피로 확인합니다.
    after = max([have_last] + ([max(ix_days)] if ix_days else []))
    extra, unknown = _kr_days_beyond_index(after, lc)
    days = sorted(days | {d for d in extra if d not in have})
    say = (lambda msg: detail("%s", msg.strip())) if quiet else log
    if not days:
        if unknown:
            say(f"  · {lc:%m-%d} 한국 시세가 아직 공개 데이터에 없고, 그날 장이 열렸는지도 확인하지 못해 "
                f"{have_last:%Y-%m-%d}까지로 분석합니다(다음 스캔 때 다시 시도)")
            return panel, True
        return panel, False
    names = ", ".join(d.strftime("%m-%d") for d in days)
    if not _yahoo_has_days(syms, days):
        say(f"  · 한국거래소 공개 데이터에 {names} 종목 시세가 없고 야후에서도 받지 못해 그 날짜를 빼고 분석합니다(다음 스캔 때 다시 시도)")
        return panel, True
    say(f"  · 한국거래소 공개 데이터에 {names} 종목 시세가 아직 없어 그 날짜만 야후에서 받습니다")
    try:
        st0 = (days[0] - pd.Timedelta(days=7)).date().isoformat()
        more = yf_download(syms, st0, chunk=1) if quiet else yf_download_ex(syms, st0, label="최근 시세 보충")[0]
    except Exception as e:  # noqa: BLE001
        detail("야후 최근 시세 보충 실패: %r", e, level=logging.WARNING)
        more = {}
    mc = (more or {}).get("Close")
    if mc is None or mc.empty:
        say(f"  ! 야후 보충도 실패해 {names}를 빼고 분석합니다(다음 스캔 때 다시 시도)")
        return panel, True
    out = {}
    for f in FIELDS:
        a, b = panel[f], (more or {}).get(f)
        if b is None or b.empty:
            out[f] = a
            continue
        b = b.copy()
        b.index = pd.to_datetime(b.index).normalize()
        b = b.loc[b.index.isin(days)].reindex(columns=a.columns)
        b = b.loc[~b.index.duplicated(keep="last")]
        out[f] = pd.concat([a.loc[~pd.to_datetime(a.index).normalize().isin(b.index)], b]).sort_index()
    got = out["Close"].reindex(days)
    n = int(got.notna().sum(axis=1).min()) if len(got) else 0
    ok = n > 0.5 * out["Close"].shape[1]
    say(f"    → {n:,}개 종목의 {names} 시세를 채웠습니다" + ("" if ok else " (절반이 안 돼 다음 스캔 때 다시 시도)"))
    return out, not ok


def _load_prices(uni: pd.DataFrame, cfg, cache_dir: Path) -> dict:
    cache_dir = Path(cache_dir)
    syms = uni["yf"].astype(str).tolist()
    src = getattr(cfg, "source", "auto")
    # 약 2년(≈520봉): 차트의 VIDYA(ATR 200·가변 평균)가 트레이딩뷰와 거의 같아지려면 이만큼 필요
    HIST_DAYS = int(getattr(cfg, "hist_days", 760) or 760)     # 자동매매 주문표는 장부 기간만큼 더 길게 받음
    key = hashlib.md5((",".join(syms) + src + str(HIST_DAYS) + "fill3").encode()).hexdigest()[:8]
    cache = cache_dir / f"{cfg.market}_{dt.date.today():%Y%m%d}_{key}.pkl"
    start = (dt.date.today() - dt.timedelta(days=HIST_DAYS)).isoformat()
    for old in cache_dir.glob(f"{cfg.market}_*_*.pkl"):          # 지난 날짜 캐시 정리
        if old.name[len(cfg.market) + 1:len(cfg.market) + 9] < f"{dt.date.today() - dt.timedelta(days=3):%Y%m%d}":
            try:
                old.unlink()
            except OSError:
                pass
    panel, perm, from_yahoo, incomplete, retry_fill = None, set(), False, False, False
    if cache.exists() and not cfg.refresh:
        try:
            obj = pd.read_pickle(cache)
            stale_src = False
            if isinstance(obj, dict) and cfg.market == "kr" and src in ("auto", "public"):
                cur = _krx_src_sig(cache_dir)
                stale_src = cur is not None and obj.get("src_sig") != cur
            if stale_src:
                log("  · 캐시를 만든 뒤 한국거래소 원천 시세가 바뀌어(지난 날짜 정정 등) 시세를 새로 계산합니다")
            elif isinstance(obj, dict) and "panel" in obj and obj.get("stamp") == cache_stamp(cfg.market):
                panel, perm, from_yahoo = obj["panel"], set(obj.get("perm", ())), bool(obj.get("yahoo"))
                incomplete = bool(obj.get("incomplete"))
                retry_fill = incomplete and time.time() - float(obj.get("saved", 0)) > 1800   # 30분 지나면 빠진 날 다시 시도
                log(f"  · 오늘 받은 가격 캐시 사용({len(_got(panel)):,}개 종목)")
            else:
                log("  · 캐시를 받은 뒤 장이 마감돼서(또는 형식이 옛것이라) 시세를 새로 받습니다")
        except Exception as e:  # noqa: BLE001
            detail("가격 캐시 읽기 실패, 새로 받음: %r", e, level=logging.WARNING)
            panel = None
    if panel is not None:
        have = _got(panel)
        miss = [s for s in syms if s not in have and s.upper() not in perm]
        dirty = False
        if from_yahoo and src in ("auto", "yahoo") and len(miss) > max(20, 0.01 * len(syms)):
            log(f"  · 지난번에 받지 못한 {len(miss):,}개 종목을 이어서 받습니다")
            more, p2 = yf_download_ex(miss, start, label="가격(이어 받기)")
            panel, perm, dirty = _merge_panels(panel, more), perm | p2, True
        if retry_fill:
            panel, incomplete = _fill_recent(panel, syms, cfg.market, cache_dir, src)
            dirty = True
        if dirty:
            _save_price_cache(cache, panel, perm, from_yahoo, incomplete)
        return panel
    panel = _empty_panel()
    if cfg.market == "kr":
        if src in ("auto", "public"):
            log(f"  · 한국거래소 전 종목 시세(FinanceData 공개 데이터)를 확인하는 중: {len(syms):,}개 종목")
            progress(note="한국거래소 공개 데이터")
            try:
                panel = krx_panel(syms, start, cache_dir)
            except Exception as e:  # noqa: BLE001
                detail("한국거래소 공개 데이터 실패: %r", e, level=logging.WARNING)
                log(f"  ! 한국거래소 공개 데이터 실패: {_short_err(e)}")

        if src in ("auto", "yahoo") and len(_got(panel)) < 0.5 * len(syms):
            have = _got(panel)
            missing = [s for s in syms if s not in have]
            log(f"  · 야후 파이낸스로 {len(missing):,}개 종목을 받습니다(수 분 걸릴 수 있습니다)")
            more, perm = yf_download_ex(missing, start, label="가격")
            panel, from_yahoo = _merge_panels(panel, more), True
        if len(_got(panel)) < 0.5 * len(syms):
            try:
                have = _got(panel)
                rest = [s for s in syms if s not in have]
                log("  · FinanceDataReader(네이버 시세)로 보충합니다")
                panel = _merge_panels(panel, _fdr_download(rest, start))
            except ImportError:
                pass
    else:
        if src in ("auto", "yahoo"):
            log(f"  · 야후 파이낸스에서 받는 중: {len(syms):,}개 종목(처음엔 5~15분, 같은 날 다시 하면 캐시 사용)")
            panel, perm = yf_download_ex(syms, start, label="가격")
            from_yahoo = True
        if src == "public" or len(_got(panel)) < 0.5 * len(syms):
            log("  · 대체 데이터(깃허브 공개 미러: S&P 500·나스닥 100, 원천 야후)를 씁니다. "
                "이 경우 분석 대상이 약 550개 대형주로 줄고 RS 등급도 그 안에서의 순위입니다.")
            try:
                have = _got(panel)
                panel = _merge_panels(panel, us_mirror_panel([s for s in syms if s not in have], start, cache_dir))
            except Exception as e:  # noqa: BLE001
                log(f"  ! 대체 데이터도 실패: {_short_err(e)}")
    got = _got(panel)
    if not got:
        raise RuntimeError("가격 데이터를 하나도 받지 못했습니다. 인터넷 연결을 확인하고 잠시 후 다시 실행하세요.")
    panel, incomplete = _fill_recent(panel, syms, cfg.market, cache_dir, src)
    _save_price_cache(cache, panel, perm, from_yahoo, incomplete)
    return panel


def _save_price_cache(cache: Path, panel: dict, perm: set, from_yahoo: bool, incomplete: bool = False) -> None:
    try:
        tmp = cache.with_name(cache.name + f".{os.getpid()}.part")
        market = cache.name.split("_")[0]
        src_sig = _krx_src_sig(cache.parent) if market == "kr" else None
        pd.to_pickle({"panel": {f: panel[f] for f in FIELDS}, "perm": sorted(perm), "yahoo": from_yahoo,
                      "stamp": cache_stamp(market), "incomplete": bool(incomplete), "saved": time.time(),
                      "src_sig": src_sig}, tmp)
        safe_replace(tmp, cache)
    except Exception as e:  # noqa: BLE001
        detail("가격 캐시 저장 실패: %r", e, level=logging.WARNING)


def _log_coverage(panel: dict, syms: list) -> None:
    got = _got(panel)
    last = panel["Close"].index.max()
    log(f"  · 시세 확보: {len(got):,}/{len(syms):,}개 종목, 분석 기준일(마지막 완성 거래일) {last.date() if pd.notna(last) else '-'}")


def load_indexes(cfg, cache_dir: Path | None = None) -> dict:
    cache_dir = Path(cache_dir or getattr(cfg, "cache", "screener_cache"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    start = (dt.date.today() - dt.timedelta(days=3 * 365)).isoformat()
    src = getattr(cfg, "source", "auto")
    out = {}
    for ysym, label, key in INDEX_SPECS[cfg.market]:
        df = None
        if cfg.market == "kr":
            tries = ["krx", "yahoo"] if src != "yahoo" else ["yahoo", "krx"]
        else:
            tries = ["yahoo", "mirror"] if src != "public" else ["mirror"]
        for t in tries:
            try:
                if t == "krx":
                    df = krx_index({"KOSPI": "ks11", "KOSDAQ": "kq11"}[key], start, cache_dir)
                    if src == "auto":            # 저녁엔 지수 파일이 하루 늦음 → 시장 상태가 전날 것으로 나오지 않게
                        try:
                            df = fill_index_tail(df, ysym, last_complete_day("kr"))
                        except Exception as e:  # noqa: BLE001
                            log(f"  ! {label} 지수 최근일 보충 실패: {_short_err(e)}")
                        if df is not None and len(df) and df.index[-1] < pd.Timestamp(last_complete_day("kr")):
                            log(f"  · {label} 지수는 {df.index[-1]:%Y-%m-%d}까지(그 뒤가 휴장일이 아니면 시장 상태가 그 날짜 기준)")
                elif t == "mirror":
                    p = us_mirror_panel([ysym], (dt.date.today() - dt.timedelta(days=760)).isoformat(), cache_dir)
                    df = pd.DataFrame({f: p[f][ysym] for f in FIELDS}) if ysym in _got(p) else None
                else:
                    p = yf_download([ysym], start, chunk=1)
                    df = pd.DataFrame({f: p[f].iloc[:, 0] for f in FIELDS if not p[f].empty}) if _got(p) else None
            except Exception as e:  # noqa: BLE001
                detail("지수 %s(%s) 실패: %r", ysym, t, e, level=logging.WARNING)
                df = None
            if df is not None and "Close" in df and df["Close"].dropna().size > 60:
                break
            df = None
        if df is None:
            log(f"  ! 지수 데이터 없음: {label}")
            continue
        df.index = pd.to_datetime(df.index)
        if getattr(df.index, "tz", None) is not None:
            df.index = df.index.tz_localize(None)
        out[key] = {"label": label, "df": clean_df(df.sort_index(), cfg.market)}
    return out


def get_usdkrw(cfg) -> float:
    if getattr(cfg, "fx", None):
        return float(cfg.fx)
    try:
        yf = _need_yf()
        h = yf.Ticker("KRW=X").history(period="10d")
        v = float(h["Close"].dropna().iloc[-1])
        if 500 < v < 3000:
            return v
    except Exception as e:  # noqa: BLE001
        detail("환율(야후) 실패: %r", e, level=logging.WARNING)
    try:
        import json as _json
        j = _json.loads(http_get("https://open.er-api.com/v6/latest/USD", timeout=(6, 15), retries=0))
        v = float(j["rates"]["KRW"])
        if 500 < v < 3000:
            return v
    except Exception as e:  # noqa: BLE001
        detail("환율(대체) 실패: %r", e, level=logging.WARNING)
    log("  ! 환율 자동 조회 실패 → 1,400원으로 계산합니다(설정에서 환율을 직접 넣을 수 있습니다)")
    return 1400.0


# ─────────────────────────────── 시장 상태 ───────────────────────────────
def _ma_state(c: pd.Series) -> str:
    s50, s200 = c.rolling(50).mean().iloc[-1], c.rolling(200).mean().iloc[-1]
    last = c.iloc[-1]
    if last > s50 and s50 > s200:
        return "상승 확인"
    if last > s200:
        return "압력 받는 상승"
    return "조정"


def market_state(df: pd.DataFrame, ftd_pct: float = 1.25, scale: float = 1.0, year: int = 252) -> dict:
    """IBD식 시장 상태 근사.
    · 분산일: 지수가 0.2% 이상 하락 + 전일보다 거래량 증가. 25거래일이 지나거나
      지수가 그날 종가보다 5% 이상 오르면 소멸. 팔로스루 데이 이전 분산일은 세지 않음.
    · 조정 진입: 종가 < 50일선 이면서 (분산일 6개 이상 또는 63일 고점 대비 -8% 이하)
    · 조정 탈출: 랠리 시도 4일째 이후 +1.25% 이상 상승 + 전일보다 거래량 증가(팔로스루 데이)
      (보완 규칙: FTD가 없어도 50일선 위에서 63일 고점의 3% 안까지 회복하면 조정 종료로 봄)
    · 상승 중 분산일 5개 이상 또는 50일선 아래 → '압력 받는 상승'
    scale: 변동성이 큰 시장은 하락·상승 폭 기준을 그만큼 넓힘(기본 1)
    """
    df = df.dropna(subset=["Close"])
    c = df["Close"].astype(float).values
    n = len(c)
    info = {"state": "알 수 없음", "dd": None, "ftd": None, "method": "", "close": None,
            "above50": None, "above200": None, "drawdown": None}
    if n < 70:
        return info
    cs = pd.Series(c, index=df.index)
    sma50 = cs.rolling(50).mean().values
    sma200 = cs.rolling(200).mean().values
    info.update(close=c[-1], above50=bool(c[-1] > sma50[-1]),
                above200=bool(c[-1] > sma200[-1]) if not np.isnan(sma200[-1]) else None)
    vol = df["Volume"].astype(float).values if "Volume" in df.columns else None
    has_vol = vol is not None and np.nan_to_num(vol).astype(bool).mean() > 0.8
    if not has_vol:
        info.update(state=_ma_state(cs), method="이동평균 기준(지수 거래량 없음)")
        return info
    chg = np.r_[np.nan, c[1:] / c[:-1] - 1]
    is_dd = np.r_[False, (chg[1:] <= -0.002 * scale) & (vol[1:] > vol[:-1])]
    roll_hi = cs.rolling(round(year / 4), min_periods=20).max().values
    mode, rally_low, rally_day = "up", np.nan, 0
    last_ftd = reset_t = last_recover = None
    dd_days: list = []
    cnt = 0
    for t in range(60, n):
        if is_dd[t]:
            dd_days.append(t)
        dd_days = [d for d in dd_days if t - d < 25]
        active = [d for d in dd_days if c[d:t + 1].max() < c[d] * (1 + 0.05 * scale) and (reset_t is None or d > reset_t)]
        cnt = len(active)
        draw = c[t] / roll_hi[t] - 1
        if mode == "up":
            if c[t] < sma50[t] and (cnt >= 6 or draw <= -0.08 * scale):
                mode, rally_low, rally_day = "corr", c[t], 0
        else:
            if np.isnan(rally_low) or c[t] < rally_low:
                rally_low, rally_day = c[t], 0
            elif rally_day == 0:
                if c[t] > c[t - 1]:
                    rally_day = 1
            else:
                rally_day += 1
                if rally_day >= 4 and chg[t] >= ftd_pct * scale / 100 and vol[t] > vol[t - 1]:
                    mode, last_ftd, reset_t = "up", t, t
                    continue
            if mode == "corr" and c[t] > sma50[t] and draw >= -0.03 * scale:
                mode, last_recover, reset_t = "up", t, t
    t = n - 1
    if mode == "corr":
        state = "조정"
    elif c[t] >= sma50[t] and cnt <= 4:
        state = "상승 확인"
    elif last_ftd is not None and reset_t == last_ftd and t - last_ftd <= 25 and c[t] < sma50[t]:
        state = "상승 시도(FTD 후)"
    else:
        state = "압력 받는 상승"
    info.update(state=state, dd=cnt, method="분산일·팔로스루 데이",
                ftd=df.index[last_ftd].date() if last_ftd is not None else None,
                recover=df.index[last_recover].date() if last_recover is not None and reset_t == last_recover else None,
                drawdown=c[t] / roll_hi[t] - 1)
    return info


def summarize_market(idx: dict, cfg) -> dict:
    states = {}
    for key, v in idx.items():
        mk = getattr(cfg, "market", "")
        s = market_state(v["df"], cfg.ftd_pct, 1.0, year_bars(mk))
        s["label"] = v["label"]
        states[key] = s
    return states


def state_rules(state: str):
    return MARKET_RULES.get(state, (0.5, 50.0))


# ─────────────────────────────── 지표 계산 ───────────────────────────────
YEAR_BARS = {"us": 252, "kr": 252}     # 1년 = 봉 수


def year_bars(market: str) -> int:
    return YEAR_BARS.get(market, 252)


def tt_frames(C, H, L, year: int = 252) -> dict:
    """트렌드 템플릿·RS 원재료. 여러 종목(DataFrame)과 한 종목(Series)에 똑같이 쓰입니다.
    year: 1년의 봉 수(252). 52주 고저·RS 기간·'200일선 1개월 상승'에 씁니다.
    이동평균(50·150·200)은 차트 관례대로 봉 수 그대로."""
    q, m1 = round(year / 4), round(year / 12)
    sma50 = C.rolling(50, min_periods=50).mean()
    sma150 = C.rolling(150, min_periods=150).mean()
    sma200 = C.rolling(200, min_periods=200).mean()
    hi52 = H.rolling(year, min_periods=year).max()
    lo52 = L.rolling(year, min_periods=year).min()
    # IBD식 RS 원점수: 최근 3개월 40%, 6·9·12개월 누적수익률 각 20%
    rs_raw = (0.4 * (C / C.shift(q) - 1) + 0.2 * (C / C.shift(2 * q) - 1)
              + 0.2 * (C / C.shift(3 * q) - 1) + 0.2 * (C / C.shift(year) - 1))
    cond = {
        "c1": (C > sma150) & (C > sma200),
        "c2": sma150 > sma200,
        "c3": sma200 > sma200.shift(m1 + 1),
        "c4": (sma50 > sma150) & (sma50 > sma200),
        "c5": C > sma50,
        "c6": C >= lo52 * 1.30,
        "c7": C >= hi52 * 0.75,
    }
    price_ok = cond["c1"] & cond["c2"] & cond["c3"] & cond["c4"] & cond["c5"] & cond["c6"] & cond["c7"]
    return {"sma50": sma50, "sma150": sma150, "sma200": sma200, "hi52": hi52, "lo52": lo52,
            "rs_raw": rs_raw, "cond": cond, "price_ok": price_ok}


def compute_cross_section(panel: dict, year: int = 252) -> tuple:
    C = panel["Close"].astype(float).ffill(limit=3)
    H = panel["High"].reindex_like(C).astype(float).fillna(C)
    L = panel["Low"].reindex_like(C).astype(float).fillna(C)
    V = panel["Volume"].reindex_like(C).astype(float).fillna(0)
    fr = tt_frames(C, H, L, year)
    m1 = round(year / 12) + 1
    cond, price_ok, rs_raw = fr["cond"], fr["price_ok"], fr["rs_raw"]
    rs = (rs_raw.rank(axis=1, pct=True) * 98 + 1).round()     # 전 종목 백분위 1~99
    tt = price_ok & (rs >= 70)
    valid = C.iloc[-1].notna() & rs.iloc[-1].notna()
    i20 = -21 if len(C) > 21 else 0
    breadth = {
        "date": C.index[-1].date(),
        "universe": int(valid.sum()),
        "tt_now": int(tt.iloc[-1].sum()),
        "tt_20d": int(tt.iloc[i20].sum()),
        "above200": float((C.iloc[-1] > fr["sma200"].iloc[-1])[valid].mean() * 100) if valid.any() else float("nan"),
    }
    last = pd.DataFrame({
        "close": C.iloc[-1], "prev_close": C.iloc[-2] if len(C) > 1 else np.nan,
        "sma50": fr["sma50"].iloc[-1], "sma150": fr["sma150"].iloc[-1], "sma200": fr["sma200"].iloc[-1],
        "hi52": fr["hi52"].iloc[-1], "lo52": fr["lo52"].iloc[-1], "rs": rs.iloc[-1], "rs_raw": rs_raw.iloc[-1],
        "ret1m": C.iloc[-1] / C.iloc[-m1] - 1 if len(C) > m1 else np.nan,
        "avgvol50": V.rolling(50).mean().iloc[-1],
        "value50": (C * V).rolling(50).mean().iloc[-1],
        **{k: v.iloc[-1] for k, v in cond.items()},
        "price_ok": price_ok.iloc[-1], "tt": tt.iloc[-1],
    })
    last["tt_count"] = last[list(cond)].sum(axis=1) + (last["rs"] >= 70)
    return last, breadth, (C, H, L, V)


def analyze_base(high, low, lb: int = 5, rb: int = 3, recover: float = 0.5, keep: int = 6, max_span: int = 400):
    """스윙 고점으로 베이스 안의 수축(VCP)을 찾습니다. TradingView 지표와 같은 규칙입니다.
    · 스윙 고점: 왼쪽 lb개 봉보다 높고 오른쪽 rb개 봉 이상인 고가 (rb봉 뒤에 확정)
    · 베이스 최고점(왼쪽 고점)보다 높은 스윙 고점 → 새 베이스 시작(수축 목록 초기화)
    · 그 아래의 스윙 고점이 진행 중인 수축 폭의 50% 이상을 회복 → 그 수축 확정, 새 수축 시작
    · 피벗 = 진행 중인 수축의 시작 고점, 손절 기준 = 그 이후 최저가
    """
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    n = len(h)
    if n < lb + rb + 10:
        return None
    s = pd.Series(h)
    left_max = s.shift(1).rolling(lb, min_periods=lb).max().values
    right_max = s[::-1].shift(1).rolling(rb, min_periods=rb).max()[::-1].values
    is_ph = (h > left_max) & (h >= right_max)
    cur_h, cur_bar, base_start, base_high, depths = np.nan, -1, -1, np.nan, []
    for k in np.flatnonzero(is_ph):
        v = h[k]
        if np.isnan(base_high) or v > base_high:
            cur_h, cur_bar, base_start, base_high, depths = v, k, k, v, []
            continue
        span = min(k - cur_bar - 1, max_span)
        if span <= 0:
            continue
        seg = lo[k - span:k]
        if np.all(np.isnan(seg)):
            continue
        trough = np.nanmin(seg)
        if v >= trough + recover * (cur_h - trough):
            depths.append((cur_h - trough) / cur_h)
            depths = depths[-keep:]
            cur_h, cur_bar = v, k
    if cur_bar < 0:
        return None
    tail = lo[cur_bar + 1:]
    low_since = np.nanmin(tail) if tail.size and not np.all(np.isnan(tail)) else np.nan
    cur_depth = (cur_h - low_since) / cur_h if not np.isnan(low_since) else 0.0
    return {"pivot": cur_h, "pivot_idx": cur_bar, "stop_low": low_since, "cur_depth": cur_depth,
            "contractions": depths + [cur_depth], "base_start": base_start, "base_len": n - 1 - base_start,
            "base_high": base_high}


def vcp_sequence(contr: list) -> list:
    """가장 큰 수축부터 센 수축 순서. 고점 부근의 작은 흔들림은 왼쪽 벽의 일부로 보고 뺍니다."""
    if not contr:
        return []
    j = int(np.argmax(contr))
    return list(contr[j:])


TIGHT = 0.06            # 6% 이하 수축은 '촘촘한 구간'의 흔들림으로 보고 순서 위반으로 치지 않음
MAX_BASE_DEPTH = 0.40   # 가장 큰 수축이 40%를 넘는 깊은 베이스는 VCP로 인정하지 않음(실패 확률이 높음)


def vcp_shape_ok(contr: list) -> bool:
    """가장 큰 수축부터 2회 이상, 매번 직전의 1.1배 이하(6% 이하 흔들림은 허용),
    마지막이 가장 큰 수축의 60% 이하."""
    seq = vcp_sequence(contr)
    if len(seq) < 2 or seq[0] <= 0:
        return False
    prev = seq[0]
    for d in seq[1:]:
        if d > prev * 1.1 and d > TIGHT:
            return False
        prev = d
    return seq[-1] <= seq[0] * 0.6 and seq[0] <= MAX_BASE_DEPTH


def base_series(high, low, lb: int = 5, rb: int = 3, recover: float = 0.5, keep: int = 6, max_span: int = 400) -> dict:
    """analyze_base와 같은 규칙을 봉마다 흘려 보내며 계산합니다(차트에 피벗·손절선을 그리는 용도).
    마지막 봉의 결과는 analyze_base와 같습니다. 수축마다 시작 고점·저점의 위치도 돌려줍니다."""
    h = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    n = len(h)
    piv = np.full(n, np.nan)
    lows = np.full(n, np.nan)
    if n < lb + rb + 2:
        return {"pivot": piv, "low_since": lows, "contractions": [], "base_start": -1}
    s = pd.Series(h)
    left_max = s.shift(1).rolling(lb, min_periods=lb).max().values
    right_max = s[::-1].shift(1).rolling(rb, min_periods=rb).max()[::-1].values
    is_ph = (h > left_max) & (h >= right_max)
    cur_h, cur_bar, base_start, base_high = np.nan, -1, -1, np.nan
    done: list = []
    low_since, low_idx = np.nan, -1

    def _min_after(k, t):
        seg = lo[k + 1:t + 1]
        if seg.size == 0 or np.all(np.isnan(seg)):
            return np.nan, -1
        j = int(np.nanargmin(seg))
        return seg[j], k + 1 + j

    for t in range(n):
        if cur_bar >= 0 and t > cur_bar and not np.isnan(lo[t]) and (np.isnan(low_since) or lo[t] < low_since):
            low_since, low_idx = lo[t], t
        k = t - rb
        if k >= lb and is_ph[k]:
            v = h[k]
            if np.isnan(base_high) or v > base_high:
                cur_h, cur_bar, base_start, base_high, done = v, k, k, v, []
                low_since, low_idx = _min_after(k, t)
            else:
                span = min(k - cur_bar - 1, max_span)
                if span > 0:
                    seg = lo[k - span:k]
                    if not np.all(np.isnan(seg)):
                        j = int(np.nanargmin(seg))
                        trough = seg[j]
                        if v >= trough + recover * (cur_h - trough):
                            done.append({"start": cur_bar, "trough": k - span + j, "high": cur_h, "low": trough,
                                         "depth": (cur_h - trough) / cur_h})
                            done = done[-keep:]
                            cur_h, cur_bar = v, k
                            low_since, low_idx = _min_after(k, t)
        piv[t] = cur_h
        lows[t] = low_since
    contr = list(done)
    if cur_bar >= 0 and not np.isnan(low_since):
        contr.append({"start": cur_bar, "trough": low_idx, "high": cur_h, "low": low_since,
                      "depth": (cur_h - low_since) / cur_h, "current": True})
    return {"pivot": piv, "low_since": lows, "contractions": contr, "base_start": base_start, "base_high": base_high}


# ─────────────────────────────── 실적·수급 ───────────────────────────────
def fetch_fundamentals(yf_sym: str) -> dict:
    res = {"eps_g": None, "eps_accel": None, "turnaround": False, "rev_g": None, "roe": None, "next_earn": None}
    yf = _need_yf()
    try:
        tk = yf.Ticker(yf_sym)
    except Exception:  # noqa: BLE001
        return res
    try:
        q = tk.quarterly_income_stmt
        if q is not None and not q.empty:
            q = q.reindex(columns=sorted(q.columns, reverse=True))

            def row(names):
                for nm in names:
                    if nm in q.index:
                        x = pd.to_numeric(q.loc[nm], errors="coerce").values.astype(float)
                        if np.sum(~np.isnan(x)) >= 5:
                            return x
                return None

            def yoy(a, i):
                if a is None or len(a) <= i + 4:
                    return None
                cur, base = a[i], a[i + 4]
                if np.isnan(cur) or np.isnan(base) or base == 0:
                    return None
                return (cur - base) / abs(base)

            eps = row(["Diluted EPS", "Basic EPS"])
            if eps is None:
                eps = row(["Net Income Common Stockholders", "Net Income"])
            rev = row(["Total Revenue", "Operating Revenue"])
            if eps is not None and len(eps) > 4 and not np.isnan(eps[0]) and not np.isnan(eps[4]):
                if eps[4] <= 0 < eps[0]:
                    res["turnaround"] = True
                elif eps[0] > 0:
                    res["eps_g"] = yoy(eps, 0)
                else:
                    res["eps_g"] = -1.0
                g1 = yoy(eps, 1)
                if res["eps_g"] is not None and g1 is not None:
                    res["eps_accel"] = bool(res["eps_g"] > g1)
            res["rev_g"] = yoy(rev, 0)
    except Exception:  # noqa: BLE001
        pass
    try:
        info = tk.info or {}
        if res["eps_g"] is None and not res["turnaround"] and info.get("earningsQuarterlyGrowth") is not None:
            res["eps_g"] = float(info["earningsQuarterlyGrowth"])
        if res["rev_g"] is None and info.get("revenueGrowth") is not None:
            res["rev_g"] = float(info["revenueGrowth"])
        if info.get("returnOnEquity") is not None:
            res["roe"] = float(info["returnOnEquity"])
    except Exception:  # noqa: BLE001
        pass
    try:
        cal = tk.calendar
        ed = None
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
        elif isinstance(cal, pd.DataFrame) and "Earnings Date" in cal.index:
            ed = cal.loc["Earnings Date"].iloc[0]
        if isinstance(ed, (list, tuple)):
            ed = ed[0] if ed else None
        if ed is not None:
            res["next_earn"] = pd.Timestamp(ed).date()
    except Exception:  # noqa: BLE001
        pass
    return res


def _fund_ok(f) -> bool:
    """실적 숫자(EPS·매출 성장, ROE, 흑자 전환)가 하나라도 있으면 True. 발표일만 있는 것은 자료 없음."""
    return bool(f) and (bool(f.get("turnaround")) or any(f.get(k) is not None for k in ("eps_g", "rev_g", "roe")))


def primary_ready(market: str) -> bool:
    import primary_data as pdx
    return bool(pdx.sec_ua()) if market == "us" else bool(pdx.dart_key())


def fetch_fund_combined(yf_sym: str, market: str, cache_dir, use_yahoo: bool = True) -> dict:
    """원본 공시(미국 SEC, 한국 DART 키가 있으면 DART)를 먼저 쓰고, 빈 곳과 다음 실적 발표일은 야후로 채웁니다."""
    import primary_data as pdx
    f: dict = {}
    try:
        if market == "us" and pdx.sec_ua() and not pdx.SEC_BLOCK["why"]:
            f = pdx.sec_fundamentals(yf_sym, Path(cache_dir))
        elif pdx.dart_key():
            f = pdx.dart_fundamentals(yf_sym.split(".")[0], Path(cache_dir))
    except FileNotFoundError:
        f = {}
    except PermissionError as e:
        if not _RT.get("sec_warned"):
            _RT["sec_warned"] = True
            log(f"  ! {e}. 이번에는 야후로 상위 종목만 조회합니다.")
        f = {}
    except Exception as e:  # noqa: BLE001
        detail("원본 공시 실적 실패 %s: %r", yf_sym, e, level=logging.WARNING)
        f = {}
    if use_yahoo:
        try:
            y = fetch_fundamentals(yf_sym)
        except Exception:  # noqa: BLE001
            y = {}
        if not _fund_ok(f) and _fund_ok(y):
            keep = {k: f[k] for k in ("filings", "flags", "last_report", "industry") if k in f}
            f = {**y, **keep, "source": "야후 파이낸스", "eps_basis": "EPS"}
        if y.get("next_earn"):
            f["next_earn"] = y["next_earn"]
    ne, lr = f.get("next_earn"), f.get("last_report")
    if ne and lr and str(ne)[:10] <= str(lr)[:10]:
        f.pop("next_earn", None)                    # 야후가 지난 발표일을 줄 때가 있음
    return f


def fetch_fundamentals_many(syms: list, fetcher=None, workers: int = 4, budget: float = 150.0,
                            source: str = "야후", stop_on_streak: bool = True) -> dict:
    """여러 종목 실적을 동시에 조회합니다. 전체 시간 상한(budget초)을 넘기거나, 처음부터 계속 실패하거나,
    요청 제한으로 연속 실패하면 멈추고 받은 것까지만 돌려줍니다(멈춘 조회가 있어도 기다리지 않음)."""
    fetcher = fetcher or fetch_fundamentals
    syms = list(dict.fromkeys(syms))
    results: dict = {}
    if not syms:
        return results
    q: queue.Queue = queue.Queue()
    for x in syms:
        q.put(x)
    lock = threading.Lock()
    st = {"done": 0, "ok": 0, "fail": 0, "streak": 0, "stop": False}

    def work():
        while not st["stop"]:
            try:
                sym = q.get_nowait()
            except queue.Empty:
                return
            try:
                f = fetcher(sym)
            except Exception as e:  # noqa: BLE001
                detail("실적 조회 실패 %s: %r", sym, e, level=logging.WARNING)
                f = {}
            with lock:
                results[sym] = f or {}
                st["done"] += 1
                if _fund_ok(f):
                    st["ok"] += 1
                    st["streak"] = 0
                else:
                    st["fail"] += 1
                    st["streak"] += 1

    ths = [threading.Thread(target=work, daemon=True, name=f"fund{i}") for i in range(max(1, min(workers, len(syms))))]
    for t in ths:
        t.start()
    t0, shown, why = time.time(), 0.0, ""
    while any(t.is_alive() for t in ths):
        time.sleep(0.3)
        with lock:
            done, ok, fail, streak = st["done"], st["ok"], st["fail"], st["streak"]
        now = time.time()
        progress(done=done, total=len(syms), note="실적 조회")
        if now - shown > 6:
            shown = now
            log(f"    실적 {done}/{len(syms)}")
        if ok == 0 and fail >= (6 if stop_on_streak else 40):
            why = f"실적 데이터({source})를 받지 못해 실적 조회를 건너뜁니다. 실적 등급은 '자료 없음'으로 둡니다."
        elif stop_on_streak and ok > 0 and streak >= 12:
            why = f"{source} 실적 조회가 연속으로 실패해(요청 제한으로 보임) 여기까지만 반영합니다."
        elif now - t0 > budget:
            why = f"실적 조회가 {budget:.0f}초를 넘겨 {done}개까지만 반영합니다."
        if why:
            st["stop"] = True
            log("  ! " + why if ok == 0 else "  · " + why)
            break
    with lock:
        out = dict(results)
    if not why:
        log(f"    실적 {len(out)}/{len(syms)} 완료 (실적 숫자 확보 {sum(_fund_ok(v) for v in out.values())}개)")
    return out


def fund_score(f: dict, eps_min: float, rev_min: float):
    parts = []
    if f.get("turnaround"):
        parts.append((30, 40))
    elif f.get("eps_g") is not None:
        g = f["eps_g"]
        parts.append((40 if g >= eps_min / 100 else 20 if g >= 0.10 else 0, 40))
    if f.get("eps_accel") is not None:
        parts.append((15 if f["eps_accel"] else 0, 15))
    if f.get("rev_g") is not None:
        r = f["rev_g"]
        parts.append((25 if r >= rev_min / 100 else 12 if r >= 0.10 else 0, 25))
    if f.get("roe") is not None:
        e = f["roe"]
        parts.append((20 if e >= 0.17 else 10 if e >= 0.10 else 0, 20))
    if not parts:
        return None
    return 100.0 * sum(a for a, _ in parts) / sum(b for _, b in parts)


def fund_view(f: dict, cfg) -> dict:
    """화면용 실적 묶음: 원자료 + 실적 점수·등급·근거."""
    import primary_data as pdx
    f = f or {}
    sc, g, why = pdx.earnings_grade(f, cfg.eps_min, cfg.rev_min)
    if f.get("annual_only") and g is None:
        why = ["외국 기업: 분기 실적 공시 없음(연간만)"]
    ff = {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v) for k, v in f.items()}
    return {"fund": ff, "score": sc, "grade": g, "why": why, "eps_min": cfg.eps_min, "rev_min": cfg.rev_min}


GRADE_PTS = {"A": 4, "B": 3, "C": 2, "D": 1}
PTS_GRADE = {4: "A", 3: "B", 2: "C", 1: "D"}


def combine_grade(chart: str, earn: str | None, flags: list, label: str = "실적") -> tuple:
    """최종 등급 = 차트 등급 ± 실적 ± 공시 위험. 차트 등급보다 한 단계 넘게 올리지 않습니다.
    (이야기·내러티브는 따로 반영하지 않음: 시장 대비 강도(RS)가 이미 그것을 가격으로 보여줌)
    반환: (최종 등급, 근거 목록)"""
    why = []
    severe = [x for x in flags or [] if x.get("level") == "severe"]
    caution = [x for x in flags or [] if x.get("level") == "caution" and x.get("dilute", True)]
    if chart == "D":
        return "D", ["차트 D: 기본 조건 미달"]
    pts = GRADE_PTS[chart]
    adj_e = {"A": 1, "B": 0, "C": -1, "D": -2}.get(earn, 0)
    why.append(f"{label} {earn}({adj_e:+d})" if earn else f"{label} 자료 없음(±0)")
    adj_f = -1 if caution else 0
    if caution:
        why.append(f"{caution[0]['text']}(-1)")
    if severe:
        return "D", why + [f"중대 공시: {severe[0]['text']}"]
    final = int(min(max(pts + adj_e + adj_f, 1), min(4, pts + 1)))
    return PTS_GRADE[final], why


def fetch_flows_kr(code: str, days: int = 5):
    """외국인·기관 최근 N일 순매수(억 원). pykrx는 KRX 로그인이 필요해 KRX_ID·KRX_PW 환경변수가 있을 때만 사용."""
    if not (os.getenv("KRX_ID") and os.getenv("KRX_PW")):
        return None
    try:
        from pykrx import stock
        end = dt.date.today()
        df = stock.get_market_trading_value_by_date((end - dt.timedelta(days=21)).strftime("%Y%m%d"),
                                                    end.strftime("%Y%m%d"), code)
        tail = df.tail(days)
        f = tail["외국인합계"].sum() / 1e8 if "외국인합계" in tail else np.nan
        i = tail["기관합계"].sum() / 1e8 if "기관합계" in tail else np.nan
        return float(f), float(i)
    except Exception:  # noqa: BLE001
        return None


# ─────────────────────────────── 가격 반올림 ───────────────────────────────
def krx_tick(p: float) -> float:
    for lim, tick in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return tick
    return 1000


def round_price(p: float, market: str, up: bool) -> float:
    if p is None or not np.isfinite(p):
        return np.nan
    tick = 0.01 if market == "us" else krx_tick(p)
    q = p / tick
    q = math.ceil(q - 1e-9) if up else math.floor(q + 1e-9)
    v = q * tick
    return round(v, 2) if market == "us" else float(v)


# ─────────────────────────────── 비중 계산 ───────────────────────────────
def size_position(entry: float, stop: float, equity: float, risk_pct: float, cap_pct: float,
                  market: str, pyramid: bool = True) -> dict:
    """위험 기반 수량 계산.
    수량 = (계좌 × 위험%) ÷ (평균단가 − 손절가), 단 (수량 × 평균단가) ≤ 계좌 × 비중상한
    분할 매수면 피벗 +0/+2.5/+5%에 50/30/20%를 사는 것으로 보고, 세 번 모두 체결돼도
    손절 시 손실이 위험 한도를 넘지 않도록 평균단가 기준으로 수량을 정합니다."""
    out = {"shares": 0, "tranches": [], "avg": np.nan, "value": 0.0, "weight": 0.0, "risk_act": 0.0,
           "cap_bound": False}
    if not (np.isfinite(entry) and np.isfinite(stop)) or entry <= 0 or equity <= 0:
        return out
    steps = PYRAMID if pyramid else [(1.0, 1.0)]
    prices = [round_price(entry * m, market, up=True) for _, m in steps]
    weights = [w for w, _ in steps]
    avg = float(np.dot(weights, prices))
    out["avg"] = avg
    per_share = avg - stop
    if risk_pct <= 0 or per_share <= 0:
        out["tranches"] = [(0, p) for p in prices]
        return out
    unit = 1.0
    by_risk = math.floor(equity * risk_pct / 100 / per_share / unit)
    by_cap = math.floor(equity * cap_pct / 100 / avg / unit)
    n = max(min(by_risk, by_cap), 0)
    out["cap_bound"] = by_cap < by_risk
    if pyramid and n > 0:
        n1 = int(round(n * 0.5))
        n2 = int(round(n * 0.3))
        n3 = n - n1 - n2
        counts = [n1, n2, n3]
    else:
        counts = [n]
    if unit != 1.0:
        dg = max(0, -int(math.floor(math.log10(unit))))
        counts = [round(cn * unit, dg) for cn in counts]
        n = round(n * unit, dg)
    out["tranches"] = list(zip(counts, prices))
    cost = sum(cn * pr for cn, pr in out["tranches"])
    out.update(shares=n, value=cost, weight=cost / equity * 100,
               risk_act=sum(cn * (pr - stop) for cn, pr in out["tranches"]) / equity * 100)
    return out


def grade_from(prereq: bool, q: list) -> str:
    if not prereq:
        return "D"
    k = sum(bool(x) for x in q)
    return {4: "A", 3: "B", 2: "C"}.get(k, "D")


def stage12(c: pd.Series, year: int = 252, max_days: int = 84, base_len: int = 105) -> dict:
    """1단계(바닥 다지기) → 2단계(상승) 전환 판정. 차트·스캔이 같은 함수를 씁니다.
    · 200일선이 '1개월 전보다 높음'(트렌드 템플릿 3번)으로 바뀐 지 max_days봉(약 4개월) 이내
    · 그 직전 base_len봉(약 5개월) 동안 200일선이 평평(최고÷최저 1.10 이하) = 1단계 바닥
    · 같은 기간 종가가 200일선 아래에 머문 날이 20% 이상(선 주변을 오르내린 바닥)
    급락 뒤 V자 반등은 200일선이 크게 꺾여 있어 '평평' 조건에서 빠집니다
    반환: st12(전환 여부), st12_days(200일선 상승 전환 후 봉 수, 모르면 None)"""
    out = {"st12": False, "st12_days": None}
    s = c.dropna().astype(float)
    m1 = round(year / 12)
    if len(s) < 200 + m1 + 2:
        return out
    n = len(s)
    ma = s.rolling(200, min_periods=200).mean()
    prev = ma.shift(m1 + 1)
    ok = prev.notna().values
    up = (ma > prev).values & ok
    if not up[-1]:
        return out
    down = np.flatnonzero(ok & ~up)
    if not len(down):
        return out
    turn = int(down[-1]) + 1
    days = n - turn
    out["st12_days"] = days
    a = turn - base_len
    if days > max_days or a < 0:
        return out
    w, cw = ma.values[a:turn], s.values[a:turn]
    if np.isnan(w).any() or np.isnan(cw).any() or w.min() <= 0 or cw.min() <= 0:
        return out
    out["st12"] = bool(w.max() / w.min() <= 1.10 and (cw < w).mean() >= 0.20)
    return out


# ─────────────────────────────── 종목 단위 계산 (스크리너·앱 공용) ───────────────────────────────
def stock_market_state(market: str, mkt: str, states: dict, cfg) -> tuple:
    """종목에 적용할 시장 상태와 표시 이름. 미국은 나스닥·S&P 중 나쁜 쪽, 한국은 소속 지수."""
    if getattr(cfg, "market_state", None):
        return cfg.market_state, f"{cfg.market_state} (직접 지정)"
    if market == "us":
        cand = [s for s in states.values() if s.get("state") not in (None, "알 수 없음")]
        if not cand:
            return "알 수 없음", "알 수 없음(지수 데이터 없음)"
        worst = min(cand, key=lambda s: state_rules(s["state"])[0])
        return worst["state"], f"{worst['state']} ({worst['label']} 기준)"
    key = mkt if mkt in ("KOSPI", "KOSDAQ") else "KOSPI"
    st = states.get(key, {}).get("state", "알 수 없음")
    return st, f"{st} ({'코스피' if key == 'KOSPI' else '코스닥'})"


def bench_key(market: str, mk: str = "") -> str:
    """RS선의 기준 지수."""
    if market == "us":
        return "SP500"
    return mk if mk in ("KOSPI", "KOSDAQ") else "KOSPI"


def exposure_cap_for(market: str, states: dict, cfg) -> float:
    if getattr(cfg, "market_state", None):
        return state_rules(cfg.market_state)[1]
    if market == "us":
        return state_rules(stock_market_state(market, "", states, cfg)[0])[1]
    caps = [state_rules(v["state"])[1] for v in states.values() if v.get("state") != "알 수 없음"]
    return max(caps) if caps else 50.0


def _wperf(x: pd.Series, year: int = 252) -> float:
    x = x.dropna()
    if len(x) < year + 1:
        return np.nan
    e, q = x.iloc[-1], round(year / 4)
    return (0.4 * (e / x.iloc[-q - 1] - 1) + 0.2 * (e / x.iloc[-2 * q - 1] - 1)
            + 0.2 * (e / x.iloc[-3 * q - 1] - 1) + 0.2 * (e / x.iloc[-year - 1] - 1))


def symbol_metrics(c: pd.Series, h: pd.Series, l: pd.Series, v: pd.Series, bench, cfg):
    """한 종목의 셋업(수축·피벗)·거래량·RS선 지표. 입력은 같은 날짜 인덱스의 Series."""
    hs = h.dropna()
    if hs.empty:
        return None
    base = analyze_base(hs.values[-320:], l.reindex(hs.index).values[-320:], cfg.piv_left, cfg.piv_right)
    if base is None:
        return None
    vv = v.reindex(c.index).astype(float).values
    cc = c.astype(float).values
    avg50p = np.nanmean(vv[-51:-1]) if len(vv) > 51 else np.nan
    vol10p = np.nanmean(vv[-11:-1])
    min10p = np.nanmin(vv[-11:-1])
    diff = np.diff(cc[-51:])
    vlast = vv[-len(diff):] if len(diff) else vv[:0]
    upv, dnv = np.nansum(vlast[diff > 0]), np.nansum(vlast[diff < 0])
    hh, ll = h.reindex(c.index).values, l.reindex(c.index).values
    rng20 = np.nanmax(hh[-20:]) / np.nanmin(ll[-20:]) - 1 if len(hh) >= 20 else np.nan
    rng10 = np.nanmax(hh[-10:]) / np.nanmin(ll[-10:]) - 1 if len(hh) >= 10 else np.nan
    out = dict(base)
    out.update(avg50p=avg50p, range20=rng20, range10=rng10,
               vol10_ratio=vol10p / avg50p if avg50p > 0 else np.nan,
               min10_ratio=min10p / avg50p if avg50p > 0 else np.nan,
               ud=upv / dnv if dnv > 0 else np.nan,
               vol_today=vv[-1] / avg50p if avg50p > 0 else np.nan,
               rs_line_hi=False, rs_line_near=False, rs_line_above_ma=False, rs_score=np.nan)
    out.update(stage12(c, year_bars(getattr(cfg, "market", "us"))))
    if bench is not None:
        b = bench.reindex(c.index).ffill()
        rl = (c / b).dropna()
        if len(rl) >= 200:
            hi = rl.rolling(year_bars(getattr(cfg, "market", "us")), min_periods=200).max().iloc[-1]
            out["rs_line_hi"] = bool(rl.iloc[-1] >= hi * 0.999)
            out["rs_line_near"] = bool(rl.iloc[-1] >= hi * 0.97)
        if len(rl) >= 50:
            out["rs_line_above_ma"] = bool(rl.iloc[-1] > rl.rolling(50).mean().iloc[-1])
        ws, wb = _wperf(c, year_bars(getattr(cfg, "market", "us"))), _wperf(b, year_bars(getattr(cfg, "market", "us")))
        if np.isfinite(ws) and np.isfinite(wb):
            out["rs_score"] = 100 * (1 + ws) / (1 + wb)
    return out


def derive_quality(r: dict, cfg) -> dict:
    """품질 점검 4개와 RS 판정. RS 등급이 없으면(단일 종목) RS선으로 근사합니다."""
    r["prox"] = float(np.clip(100 * (1 - (1 - r["close"] / r["hi52"]) / 0.25), 0, 100)) if r.get("hi52", 0) > 0 else 0.0
    r["stop_nat"] = r["stop_low"] * (1 - cfg.stop_buffer / 100)
    r["dist"] = r["close"] / r["pivot"] - 1
    r["q2"] = vcp_shape_ok(r["contractions"])
    r["q3"] = bool((r["vol10_ratio"] <= cfg.dry) or (r["min10_ratio"] <= 0.5))
    rs = r.get("rs")
    if rs is not None and np.isfinite(rs):
        r["rs_ok"], r["q4"] = bool(rs >= 70), bool(rs >= 80)
        r.setdefault("rs_src", "유니버스 순위")
    else:
        r["rs_ok"] = bool(r.get("rs_score", np.nan) > 100 and r.get("rs_line_above_ma", False))
        r["q4"] = bool(r.get("rs_line_near", False))
        r["rs_src"] = "근사(RS선)"
    return r


def make_plan_row(r: dict, m, f: dict, fl, st: str, st_label: str, cfg, equity: float, fx: float, today) -> dict:
    """등급·매수 시점·손절·비중을 계산해 결과 표의 한 줄을 만듭니다."""
    market = cfg.market
    mk = m.get("mkt", "")
    import primary_data as pdx
    fs, egrade, ewhy = pdx.earnings_grade(f or {}, cfg.eps_min, cfg.rev_min)
    flags = list((f or {}).get("flags") or [])
    if f and f.get("annual_only") and egrade is None:
        ewhy = ["외국 기업: 분기 실적 공시 없음(연간만)"]
    for x in flags:     # dilute=True 이면 등급 −1 (일상적인 증권신고서 S-3·F-3은 표시만)
        if "dilute" not in x:
            x["dilute"] = not str(x.get("text", "")).startswith(("주식 발행·증자 관련 공시(S-3", "주식 발행·증자 관련 공시(F-3"))
    d = r["dist"]
    if d > cfg.buy_zone / 100:
        status = "추격 금지"
    elif d >= 0:
        status = "매수 범위"
    elif d >= -cfg.near_zone / 100:
        status = "피벗 임박"
    else:
        status = "대기"
    entry_raw = r["close"] if status == "매수 범위" else r["pivot"]
    entry = round_price(entry_raw, market, up=True)
    cap_stop = entry * (1 - cfg.max_stop / 100)
    floor_stop = entry * (1 - cfg.min_stop / 100)
    capped = bool(r["stop_nat"] < cap_stop)
    widened = bool(r["stop_nat"] > floor_stop)
    stop = round_price(min(max(r["stop_nat"], cap_stop), floor_stop), market, up=False)
    q1 = not capped
    prereq = bool(r["price_ok"]) and bool(r["rs_ok"])
    chart_grade = grade_from(prereq, [q1, r["q2"], r["q3"], r["q4"]])
    grade, gwhy = combine_grade(chart_grade, egrade, flags, "실적")
    m_mult = state_rules(st)[0]
    notes = []
    surge = bool(cfg.max_1m_gain and cfg.max_1m_gain > 0 and r["ret1m"] > cfg.max_1m_gain / 100)
    risk = min(cfg.risk * m_mult * GRADE_MULT[grade] * PHASE_MULT[cfg.phase], RISK_CEILING)
    if status == "추격 금지":
        notes.append("피벗에서 너무 멀어짐: 다음 베이스·눌림 대기")
        risk = 0.0
    r10, r20 = r.get("range10", np.nan), r.get("range20", np.nan)
    pinned = bool((np.isfinite(r10) and r10 < 0.02) or (np.isfinite(r20) and r20 < 0.025))
    if pinned:
        k, v = (10, r10) if np.isfinite(r10) and r10 < 0.02 else (20, r20)
        notes.append(f"최근 {k}일 변동폭 {v * 100:.1f}%: 공개매수·합병 등으로 가격이 묶였을 수 있어 제외")
        risk = 0.0
        grade = "D"
    seq0 = vcp_sequence(r["contractions"])
    if seq0 and seq0[0] > 0.35:
        notes.append(f"베이스가 깊음(최대 수축 {seq0[0] * 100:.0f}%): 깊은 베이스는 실패가 잦음")
    if surge:
        notes.append(f"1개월 +{r['ret1m'] * 100:.0f}% 급등: 단기 반전 위험으로 제외")
        risk = 0.0
    if m_mult == 0:
        notes.append("시장 조정: 신규 매수 금지(관심목록만 유지)")
    if grade == "D":
        notes.append("등급 D: 매수 대상 아님" if chart_grade == "D" else f"최종 등급 D(차트 {chart_grade}): {gwhy[-1]}")
    for x in flags:
        if x.get("level") == "severe" or (x.get("level") == "caution" and x.get("dilute")):
            notes.append(f"공시 {x['date']}: {x['text']}")
    if f and f.get("stale"):
        notes.append(f"실적 자료가 오래됨(최근 분기 {f.get('last_end')})")
    if capped:
        notes.append(f"마지막 수축 저점이 {cfg.max_stop:g}% 밖: 최대 손절선 적용, 수축 더 기다리기 권장")
    if widened:
        notes.append(f"수축이 매우 촘촘해 손절폭을 최소 {cfg.min_stop:g}%로 넓힘")
    cap = cfg.cap_us if market == "us" else (cfg.cap_kospi if mk == "KOSPI" else cfg.cap_kosdaq)
    pos = size_position(entry, stop, equity, risk, cap, market, pyramid=not cfg.no_pyramid)
    if pos["cap_bound"] and pos["shares"] > 0:
        notes.append(f"비중 상한 {cap:g}% 적용")
    crossed = bool(r["prev_close"] <= r["pivot"] < r["close"])
    brk = ""
    if crossed:
        ok = r["vol_today"] >= 1 + cfg.breakout_vol / 100
        brk = f"돌파 {'거래량 확인' if ok else '거래량 부족'}({r['vol_today']:.1f}배)"
        if not ok:
            notes.append("거래량 없는 돌파: 다음 날 확인")
    if r["rs_line_hi"]:
        notes.append("RS선 52주 신고가")
    st12 = bool(r.get("st12")) and bool(r["price_ok"])
    if st12:
        notes.append(f"1단계 바닥에서 2단계로 전환 초기(200일선 상승 전환 {r.get('st12_days')}일째)")
    if r["base_len"] < 15:
        notes.append("베이스가 3주 미만으로 짧음")
    ne = f.get("next_earn") if f else None
    if ne and isinstance(ne, dt.date):
        dd = (ne - market_now(market).date()).days      # 데이터 기준일이 아니라 실제 오늘 기준
        if 0 <= dd <= 10:
            notes.append(f"실적 발표 D-{dd}: 발표 전 신규 매수는 위험")
    w = SCORE_WEIGHTS[market]
    rs_val = r.get("rs")
    rs_for_score = rs_val if rs_val is not None and np.isfinite(rs_val) else (85.0 if r["q4"] else 70.0 if r["rs_ok"] else 40.0)
    sc_parts = {"rs": rs_for_score, "setup": 100 * (int(q1) + int(r["q2"]) + int(r["q3"])) / 3, "prox": r["prox"],
                "fund": fs if fs is not None else 50.0}          # 실적 자료 없음 = 중립 50점(유리하지도 불리하지도 않게)
    score = sum(w[k] * v for k, v in sc_parts.items()) / sum(w[k] for k in sc_parts)
    if pinned:
        score *= 0.5
    tr = pos["tranches"] + [(0, np.nan)] * (3 - len(pos["tranches"]))
    sym = m.get("yf", "")
    return {
        "종목": m.get("sym", sym), "종목명": m.get("name", sym), "시장": mk,
        "종가": r["close"], "등급": grade, "종합점수": round(score, 1),
        "차트등급": chart_grade, "실적등급": egrade or "-",
        "등급근거": " / ".join(gwhy), "실적근거": " / ".join(ewhy),
        "실적출처": (f or {}).get("source", "") if egrade else "", "실적기준": (f or {}).get("last_end", "") if egrade else "",
        "RS등급": int(rs_val) if rs_val is not None and np.isfinite(rs_val) else None, "RS출처": r.get("rs_src", ""),
        "RS선신고가": "O" if r["rs_line_hi"] else ("근접" if r["rs_line_near"] else ""),
        "52주고가대비%": round((r["close"] / r["hi52"] - 1) * 100, 1) if r.get("hi52") else None,
        "1개월%": round(r["ret1m"] * 100, 1) if np.isfinite(r["ret1m"]) else None,
        "템플릿충족": f"{int(r['tt_count'])}/8",
        "스테이지": "1→2 전환" if st12 else ("2단계" if r["price_ok"] else ""),
        "200일선상승일": r.get("st12_days"),
        "수축(%)": " > ".join((f"{x * 100:.0f}" if x >= 0.01 else f"{x * 100:.1f}") for x in vcp_sequence(r["contractions"])),
        "VCP형태": "O" if r["q2"] else "X",
        "베이스(일)": int(r["base_len"]),
        "피벗": round_price(r["pivot"], market, up=True),
        "피벗대비%": round(d * 100, 1), "상태": status, "오늘돌파": brk,
        "손절가": stop, "손절폭%": round((entry - stop) / entry * 100, 1),
        "손절적정": "O" if q1 else "X",
        "거래량10/50": round(r["vol10_ratio"], 2) if np.isfinite(r["vol10_ratio"]) else None,
        "최저거래량/50": round(r["min10_ratio"], 2) if np.isfinite(r["min10_ratio"]) else None,
        "거래량수축": "O" if r["q3"] else "X",
        "U/D거래량비": round(r["ud"], 2) if np.isfinite(r["ud"]) else None,
        "오늘거래량배": round(r["vol_today"], 2) if np.isfinite(r["vol_today"]) else None,
        "돌파거래량": (round(float(r["avg50p"]) * (1 + cfg.breakout_vol / 100))
                     if np.isfinite(r.get("avg50p", np.nan)) and r.get("avg50p", 0) > 0 else None),   # 피벗 돌파일에 필요한 거래량
        "EPS성장%": None if not f or f.get("eps_g") is None else round(f["eps_g"] * 100, 0),
        "흑자전환": "O" if f and f.get("turnaround") else "",
        "EPS가속": {True: "O", False: "X"}.get(f.get("eps_accel") if f else None, ""),
        "매출성장%": None if not f or f.get("rev_g") is None else round(f["rev_g"] * 100, 0),
        "ROE%": None if not f or f.get("roe") is None else round(f["roe"] * 100, 0),
        "실적점수": None if fs is None else round(fs, 0),
        "다음실적발표": (f.get("next_earn") if f else None) or "",
        "외국인5일(억)": round(fl[0], 1) if fl else None, "기관5일(억)": round(fl[1], 1) if fl else None,
        "시장상태": st_label,
        "위험%": round(risk, 2), "총수량": pos["shares"],
        "1차수량": tr[0][0], "1차가격": tr[0][1], "2차수량": tr[1][0], "2차가격": tr[1][1],
        "3차수량": tr[2][0], "3차가격": tr[2][1],
        "평균단가": round(pos["avg"], 2) if np.isfinite(pos["avg"]) else None,
        "투자금(현지)": round(pos["value"], 2), "투자금(원)": round(pos["value"] * fx),
        "비중%": round(pos["weight"], 1), "실제위험%": round(pos["risk_act"], 2),
        "최대손실(원)": round(pos["risk_act"] / 100 * equity * fx),
        "비고": " / ".join(notes), "TV심볼": m.get("tv", sym),
        # 앱 화면용 내부 값(CSV에는 저장하지 않음)
        "_yf": sym, "_entry": entry, "_cap": cap, "_capped": capped, "_widened": widened, "_q": [q1, r["q2"], r["q3"], r["q4"]],
        "_m_mult": m_mult, "_g_mult": GRADE_MULT[grade], "_p_mult": PHASE_MULT[cfg.phase], "_state": st,
        "_surge": surge, "_pinned": pinned, "_noBuy": risk == 0.0,
        "_flags": flags[:8],
    }


def holding_signals(c: pd.Series, h: pd.Series, v: pd.Series, avg: float, stop: float, buy_date, cfg) -> dict:
    """보유 종목 관리 신호. 손절 → 50일선 대량 이탈 → 클라이맥스 → 8주 규칙·+20% → 2R → 21일 지수이평."""
    c = c.dropna()
    last = float(c.iloc[-1])
    stop = float(stop) if stop and stop > 0 else avg * (1 - cfg.max_stop / 100)
    sma50 = c.rolling(50).mean().iloc[-1]
    sma200 = c.rolling(200).mean().iloc[-1]
    ema21 = c.ewm(span=21, adjust=False).mean().iloc[-1]
    vv = v.reindex(c.index).astype(float)
    avg50p = vv.rolling(50).mean().shift(1).iloc[-1]
    R = avg - stop
    gain = last / avg - 1
    rmult = (last - avg) / R if R > 0 else np.nan
    sig = []
    eight = False
    if last <= stop:
        sig.append(("danger", "손절가 도달: 규칙대로 매도"))
    else:
        if np.isfinite(sma50) and last < sma50 and avg50p > 0 and vv.iloc[-1] >= avg50p * (1 + cfg.breakout_vol / 100):
            sig.append(("danger", "50일선 대량 이탈: 매도 신호"))
        ret15 = last / c.iloc[-16] - 1 if len(c) > 16 else np.nan
        if (np.isfinite(ret15) and ret15 >= 0.25) or (np.isfinite(sma200) and last >= sma200 * 1.7):
            sig.append(("warn", "클라이맥스 징후: 강세일 때 일부 매도"))
        if buy_date:
            bd = pd.Timestamp(buy_date)
            after = c.index[c.index >= bd]
            if len(after):
                early = h.reindex(after[:16]).max() / avg - 1
                eight = bool(early >= 0.20 and len(after) - 1 <= 40)
        if eight:
            sig.append(("info", "8주 보유 규칙: 매수 후 3주 안에 +20%, 손절선만 지키며 보유"))
        elif gain >= 0.20:
            sig.append(("info", "+20% 이상: 일부(1/4~1/2) 이익 실현 검토"))
        if np.isfinite(rmult) and rmult >= 2:
            sig.append(("info", "2R 도달: 손절가를 매수가로 올리기"))
        if np.isfinite(ema21) and last < ema21:
            sig.append(("warn", "21일 지수이평 아래 종가: 비중 축소 검토"))
        if not buy_date:
            sig.append(("muted", "매수일을 넣으면 8주 규칙도 판단합니다"))
        if not [s for s in sig if s[0] != "muted"]:
            sig.insert(0, ("ok", "보유 유지"))
    return {"last": last, "gain": gain, "rmult": rmult, "stop": stop, "eight_week": eight,
            "signals": [{"level": a, "text": b} for a, b in sig]}


# ─────────────────────────────── 메인 스크리닝 ───────────────────────────────

# ─────────────────────────────── 섹터(트레이딩뷰 분류) ───────────────────────────────
SECTOR_KO = {
    "Electronic Technology": "전자·반도체", "Technology Services": "소프트웨어·IT", "Health Technology": "제약·바이오",
    "Health Services": "의료 서비스", "Finance": "금융", "Producer Manufacturing": "산업재",
    "Process Industries": "화학·소재", "Non-Energy Minerals": "금속·광물", "Energy Minerals": "에너지",
    "Consumer Durables": "자동차·내구재", "Consumer Non-Durables": "필수소비재", "Consumer Services": "소비자 서비스",
    "Retail Trade": "소매", "Distribution Services": "유통", "Commercial Services": "기업 서비스",
    "Industrial Services": "산업 서비스", "Communications": "통신", "Utilities": "유틸리티",
    "Transportation": "운송", "Government": "정부", "Miscellaneous": "기타",
}
NO_SECTOR = "미분류"
_SECT: dict = {}
_KIND: dict = {}

# 세부 업종(트레이딩뷰 산업 분류 → 한글). 섹터 21개보다 잘게 나눠 쏠림을 봅니다.
INDUSTRY_KO = {
    "Aerospace & Defense": "항공·방산", "Computer Communications": "네트워크 장비", "Computer Peripherals": "컴퓨터 주변기기",
    "Computer Processing Hardware": "컴퓨터·서버", "Electronic Components": "전자부품", "Electronic Equipment/Instruments": "전자장비·계측",
    "Electronic Production Equipment": "반도체·전자 장비", "Semiconductors": "반도체", "Telecommunications Equipment": "통신장비",
    "Data Processing Services": "데이터 처리", "Information Technology Services": "IT 서비스", "Internet Software/Services": "인터넷 서비스",
    "Packaged Software": "소프트웨어", "Biotechnology": "바이오", "Medical Specialties": "의료기기", "Pharmaceuticals: Generic": "제네릭 제약",
    "Pharmaceuticals: Major": "대형 제약", "Pharmaceuticals: Other": "기타 제약", "Health Industry Services": "헬스케어 서비스",
    "Hospital/Nursing Management": "병원·요양", "Managed Health Care": "건강보험", "Medical/Nursing Services": "의료 서비스",
    "Medical Distributors": "의약품 유통", "Finance/Rental/Leasing": "여신·리스", "Financial Conglomerates": "금융 지주",
    "Investment Banks/Brokers": "증권·투자은행", "Investment Managers": "자산운용", "Investment Trusts/Mutual Funds": "투자신탁·펀드",
    "Life/Health Insurance": "생명보험", "Major Banks": "대형 은행", "Multi-Line Insurance": "종합 보험", "Property/Casualty Insurance": "손해보험",
    "Real Estate Development": "부동산 개발", "Real Estate Investment Trusts": "리츠", "Regional Banks": "지역 은행", "Savings Banks": "저축은행",
    "Specialty Insurance": "특수 보험", "Insurance Brokers/Services": "보험 중개", "Auto Parts: OEM": "자동차 부품", "Building Products": "건축 자재",
    "Electrical Products": "전기장비·배터리", "Industrial Conglomerates": "산업 복합기업", "Industrial Machinery": "산업 기계",
    "Metal Fabrication": "금속 가공", "Miscellaneous Manufacturing": "기타 제조", "Office Equipment/Supplies": "사무용품",
    "Trucks/Construction/Farm Machinery": "트럭·건설·농기계", "Agricultural Commodities/Milling": "곡물·농산물", "Chemicals: Agricultural": "농화학",
    "Chemicals: Major Diversified": "종합 화학", "Chemicals: Specialty": "특수 화학", "Containers/Packaging": "포장재", "Industrial Specialties": "산업 소재",
    "Pulp & Paper": "제지", "Textiles": "섬유", "Aluminum": "알루미늄", "Construction Materials": "건설 자재", "Forest Products": "목재",
    "Other Metals/Minerals": "기타 금속·광물", "Precious Metals": "귀금속", "Steel": "철강", "Coal": "석탄", "Integrated Oil": "종합 석유",
    "Oil & Gas Production": "석유·가스 생산", "Oil Refining/Marketing": "정유", "Automotive Aftermarket": "자동차 애프터마켓",
    "Electronics/Appliances": "가전", "Home Furnishings": "가구·인테리어", "Homebuilding": "주택 건설", "Motor Vehicles": "완성차",
    "Other Consumer Specialties": "기타 소비재", "Recreational Products": "레저용품", "Tools & Hardware": "공구", "Apparel/Footwear": "의류·신발",
    "Beverages: Alcoholic": "주류", "Beverages: Non-Alcoholic": "음료", "Consumer Sundries": "생활 잡화", "Food: Major Diversified": "종합 식품",
    "Food: Meat/Fish/Dairy": "육류·수산·유제품", "Food: Specialty/Candy": "가공식품·제과", "Household/Personal Care": "생활용품·화장품",
    "Tobacco": "담배", "Broadcasting": "방송", "Cable/Satellite TV": "케이블·위성 TV", "Casinos/Gaming": "카지노·게임",
    "Hotels/Resorts/Cruise lines": "호텔·리조트·크루즈", "Hotels/Resorts/Cruiselines": "호텔·리조트·크루즈", "Media Conglomerates": "미디어 복합기업",
    "Movies/Entertainment": "영화·엔터테인먼트", "Other Consumer Services": "기타 소비자 서비스", "Publishing: Books/Magazines": "출판",
    "Publishing: Newspapers": "신문", "Restaurants": "외식", "Apparel/Footwear Retail": "의류 소매", "Catalog/Specialty Distribution": "전문 유통",
    "Department Stores": "백화점", "Discount Stores": "할인점", "Drugstore Chains": "드럭스토어", "Electronics/Appliance Stores": "가전 매장",
    "Food Retail": "식품 소매", "Home Improvement Chains": "주택 용품점", "Internet Retail": "온라인 쇼핑", "Specialty Stores": "전문 매장",
    "Electronics Distributors": "전자 유통", "Food Distributors": "식품 유통", "Wholesale Distributors": "도매 유통",
    "Advertising/Marketing Services": "광고·마케팅", "Commercial Printing/Forms": "상업 인쇄", "Financial Publishing/Services": "금융 정보 서비스",
    "Miscellaneous Commercial Services": "기타 기업 서비스", "Personnel Services": "인력 서비스", "Contract Drilling": "시추",
    "Engineering & Construction": "건설·엔지니어링", "Environmental Services": "환경 서비스", "Oil & Gas Pipelines": "송유관·가스관",
    "Oilfield Services/Equipment": "유전 서비스·장비", "Major Telecommunications": "대형 통신사", "Specialty Telecommunications": "특수 통신",
    "Wireless Telecommunications": "무선 통신", "Alternative Power Generation": "신재생 발전", "Electric Utilities": "전력",
    "Gas Distributors": "가스", "Water Utilities": "수도", "Air Freight/Couriers": "항공 화물·택배", "Airlines": "항공사",
    "Marine Shipping": "해운", "Other Transportation": "기타 운송", "Railroads": "철도", "Trucking": "트럭 운송", "Miscellaneous": "기타",
}

# 한국거래소 업종(표준산업분류) → 짧은 이름. 없는 것은 끝의 '제조업'·'업'을 떼어 씁니다.
KSIC_SHORT = {
    "소프트웨어 개발 및 공급업": "소프트웨어", "특수 목적용 기계 제조업": "특수 기계", "전자부품 제조업": "전자부품",
    "의약품 제조업": "제약", "기타 금융업": "지주·기타 금융", "기타 화학제품 제조업": "정밀화학", "자동차 신품 부품 제조업": "자동차 부품",
    "금융 지원 서비스업": "증권·금융 서비스", "자연과학 및 공학 연구개발업": "연구개발", "의료용 기기 제조업": "의료기기",
    "반도체 제조업": "반도체", "통신 및 방송 장비 제조업": "통신장비", "1차 철강 제조업": "철강", "일반 목적용 기계 제조업": "일반 기계",
    "기초 화학물질 제조업": "기초화학", "기초 의약물질 제조업": "바이오의약품", "플라스틱제품 제조업": "플라스틱 제품",
    "전동기, 발전기 및 전기 변환 · 공급 · 제어 장치 제조업": "전력기기", "컴퓨터 프로그래밍, 시스템 통합 및 관리업": "IT 서비스",
    "기타 식품 제조업": "식품", "기타 전문 도매업": "전문 도매", "의료용품 및 기타 의약 관련제품 제조업": "의료용품",
    "영화, 비디오물, 방송프로그램 제작 및 배급업": "영상 콘텐츠", "측정, 시험, 항해, 제어 및 기타 정밀기기 제조업; 광학기기 제외": "정밀기기",
    "기타 금속 가공제품 제조업": "금속 가공", "봉제의복 제조업": "의류", "부동산 임대 및 공급업": "부동산", "건물 건설업": "건설(건축)",
    "1차 비철금속 제조업": "비철금속", "기계장비 및 관련 물품 도매업": "기계 도매", "구조용 금속제품, 탱크 및 증기발생기 제조업": "금속 구조물·탱크",
    "일차전지 및 이차전지 제조업": "2차전지", "상품 종합 도매업": "종합상사·도매", "기타 정보 서비스업": "정보 서비스", "생활용품 도매업": "생활용품 도매",
    "광고업": "광고", "영상 및 음향기기 제조업": "영상·음향기기", "건축기술, 엔지니어링 및 관련 기술 서비스업": "엔지니어링",
    "토목 건설업": "건설(토목)", "시멘트, 석회, 플라스터 및 그 제품 제조업": "시멘트", "그외 기타 전문, 과학 및 기술 서비스업": "전문 서비스",
    "기타 전기장비 제조업": "전기장비", "종합 소매업": "유통(종합 소매)", "자료처리, 호스팅, 포털 및 기타 인터넷 정보매개 서비스업": "인터넷 플랫폼",
    "신탁업 및 집합투자업": "자산운용", "전기 통신업": "통신 서비스", "항공기,우주선 및 부품 제조업": "항공·우주", "선박 및 보트 건조업": "조선",
    "사진장비 및 광학기기 제조업": "광학기기", "섬유, 의복, 신발 및 가죽제품 소매업": "의류 소매", "그외 기타 제품 제조업": "기타 제품",
    "회사 본부 및 경영 컨설팅 서비스업": "지주·경영 컨설팅", "컴퓨터 및 주변장치 제조업": "컴퓨터·주변기기", "보험업": "보험",
    "서적, 잡지 및 기타 인쇄물 출판업": "출판", "펄프, 종이 및 판지 제조업": "제지", "동물용 사료 및 조제식품 제조업": "사료",
    "화학섬유 제조업": "화학섬유", "알코올음료 제조업": "주류", "연료용 가스 제조 및 배관공급업": "도시가스", "음·식료품 및 담배 도매업": "식품 도매",
    "텔레비전 방송업": "방송", "가정용 기기 제조업": "가전", "골판지, 종이 상자 및 종이용기 제조업": "골판지·포장", "전기 및 통신 공사업": "전기·통신 공사",
    "기타 비금속 광물제품 제조업": "비금속 광물", "가구 제조업": "가구", "합성고무 및 플라스틱 물질 제조업": "합성수지·고무",
    "곡물가공품, 전분 및 전분제품 제조업": "곡물가공", "상품 중개업": "상품 중개", "기타 사업지원 서비스업": "사업지원 서비스",
    "절연선 및 케이블 제조업": "전선·케이블", "비료, 농약 및 살균, 살충제 제조업": "비료·농약", "고무제품 제조업": "고무·타이어",
    "기타 운송관련 서비스업": "운송 서비스", "도축, 육류 가공 및 저장 처리업": "육가공", "도로 화물 운송업": "육상 화물",
    "창작 및 예술관련 서비스업": "공연·예술", "오디오물 출판 및 원판 녹음업": "음악·엔터", "일반 교습 학원": "교육(학원)", "해상 운송업": "해운",
    "수산물 가공 및 저장 처리업": "수산 가공", "항공 여객 운송업": "항공사", "여행사 및 기타 여행보조 서비스업": "여행",
    "직물직조 및 직물제품 제조업": "직물", "내화, 비내화 요업제품 제조업": "요업", "은행 및 저축기관": "은행", "석유 정제품 제조업": "정유",
    "가죽, 가방 및 유사제품 제조업": "가방·가죽", "전구 및 조명장치 제조업": "조명", "실내건축 및 건축마무리 공사업": "인테리어 공사",
    "기타 과학기술 서비스업": "과학기술 서비스", "유리 및 유리제품 제조업": "유리", "무점포 소매업": "온라인·무점포 소매",
    "그외 기타 운송장비 제조업": "기타 운송장비", "자동차 부품 및 내장품 판매업": "자동차 부품 판매", "자동차용 엔진 및 자동차 제조업": "완성차",
    "기반조성 및 시설물 축조관련 전문공사업": "전문 공사", "무기 및 총포탄 제조업": "방산(무기)", "영상·오디오물 제공 서비스업": "OTT·영상 제공",
    "전기업": "발전·전력", "일반 및 생활 숙박시설 운영업": "호텔·숙박", "유원지 및 기타 오락관련 서비스업": "레저·오락", "연료 소매업": "연료 판매",
    "비알코올음료 및 얼음 제조업": "음료", "담배 제조업": "담배", "폐기물 처리업": "폐기물 처리", "해체, 선별 및 원료 재생업": "재활용",
    "보험 및 연금관련 서비스업": "보험 서비스", "재 보험업": "재보험", "떡, 빵 및 과자류 제조업": "제과", "자동차 판매업": "자동차 판매",
}
_KSIC_SPLIT = [   # 분류가 넓은 업종은 주요 제품으로 한 번 더 나눔(위에서부터 먼저 맞는 것)
    ("특수 목적용 기계 제조업", r"반도체|웨이퍼", "반도체 장비"), ("특수 목적용 기계 제조업", r"디스플레이|OLED|LCD", "디스플레이 장비"),
    ("특수 목적용 기계 제조업", r"2차\s*전지|이차\s*전지|배터리", "2차전지 장비"),
    ("전자부품 제조업", r"반도체", "반도체 부품"), ("전자부품 제조업", r"디스플레이|OLED|LCD", "디스플레이 부품"),
    ("전자부품 제조업", r"PCB|인쇄회로|기판", "PCB·기판"), ("전자부품 제조업", r"카메라", "카메라 모듈"),
    ("기타 화학제품 제조업", r"양극|음극|전해|분리막|2차\s*전지|이차\s*전지|배터리", "2차전지 소재"),
    ("기타 화학제품 제조업", r"화장품", "화장품"), ("기타 화학제품 제조업", r"반도체", "반도체 소재"),
    ("자연과학 및 공학 연구개발업", r"바이오|신약|항체|치료제|의약|백신|세포|유전자", "바이오 신약"),
    ("통신 및 방송 장비 제조업", r"반도체", "반도체"), ("소프트웨어 개발 및 공급업", r"게임", "게임"),
    ("기타 금융업", r"지주", "지주회사"), ("회사 본부 및 경영 컨설팅 서비스업", r"지주", "지주회사"),
]


def _sector_key(sym) -> str:
    return str(sym).strip().upper().replace("/", ".").replace("-", ".")


def load_sectors(market: str, cache_dir) -> dict:
    """트레이딩뷰 공개 스캐너의 전 종목 섹터·산업 분류와 다음 실적 발표일. {종목: [섹터(한글), 산업(영문), 발표일 'YYYY-MM-DD' 또는 '']}.
    하루 한 번 받아 캐시에 두고, 실패하면 30일 안의 지난 파일을 씁니다. 없으면 빈 dict."""
    today = market_now(market).date()
    hit = _SECT.get(market)
    if hit and hit[0] == today:
        return hit[1]
    d = Path(cache_dir) / "sectors"
    d.mkdir(parents=True, exist_ok=True)
    fn = d / f"{market}_{today:%Y%m%d}_v2.json"     # v2: 다음 실적 발표일 포함
    out = None
    if fn.exists():
        try:
            out = json.loads(fn.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out = None
    if out is None:
        try:
            import requests
            ep = "america" if market == "us" else "korea"
            body = {"filter": [{"left": "type", "operation": "in_range", "right": ["stock", "dr"]}],
                    "columns": ["name", "sector", "industry", "exchange", "earnings_release_next_trading_date_fq"], "range": [0, 30000]}
            r = requests.post(f"https://scanner.tradingview.com/{ep}/scan", data=json.dumps(body), timeout=(8, 60),
                              headers={"User-Agent": UA, "Content-Type": "text/plain;charset=UTF-8"})
            r.raise_for_status()
            rank = {"NASDAQ": 0, "NYSE": 0, "AMEX": 0, "NYSE ARCA": 1, "CBOE": 1, "KRX": 0}
            best = {}
            for row in r.json().get("data") or []:
                x = row.get("d") or []
                if len(x) < 4 or not x[0] or not x[1]:
                    continue
                k, pri = _sector_key(x[0]), rank.get(str(x[3]).upper(), 5)
                if k not in best or pri < best[k][0]:
                    ne = ""
                    if len(x) > 4 and isinstance(x[4], (int, float)) and x[4] > 0:
                        ne = dt.datetime.fromtimestamp(x[4], dt.timezone.utc).date().isoformat()
                    best[k] = (pri, [SECTOR_KO.get(x[1], str(x[1])), str(x[2] or ""), ne])
            out = {k: v[1] for k, v in best.items()}
            if len(out) < 500:
                raise RuntimeError(f"섹터 {len(out)}개뿐")
            _write_text_safe(fn, json.dumps(out, ensure_ascii=False))
            for old in sorted(d.glob(f"{market}_*.json"))[:-3]:
                old.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            detail("섹터 분류 받기 실패(%s): %r", market, e, level=logging.WARNING)
            olds = [f for f in sorted(d.glob(f"{market}_*.json"))
                    if f.name[len(market) + 1:len(market) + 9] >= f"{today - dt.timedelta(days=30):%Y%m%d}"]
            try:
                out = json.loads(olds[-1].read_text(encoding="utf-8")) if olds else {}
            except (OSError, ValueError):
                out = {}
    _SECT[market] = (today, out)
    return out


def next_earn_of(secmap: dict, sym, market: str):
    """트레이딩뷰 기준 다음 실적 발표일(오늘 이후만). 없으면 None."""
    v = secmap.get(_sector_key(sym)) if secmap else None
    if not v or len(v) < 3 or not v[2]:
        return None
    try:
        d = dt.date.fromisoformat(str(v[2])[:10])
    except ValueError:
        return None
    return d if d >= market_now(market).date() else None


def with_next_earn(f: dict, secmap: dict, sym, market: str) -> dict:
    """실적 자료에 다음 발표일이 없으면 트레이딩뷰 발표일로 채운 새 dict(원본은 그대로)."""
    if f and f.get("next_earn"):
        return f
    ne = next_earn_of(secmap, sym, market)
    return {**(f or {}), "next_earn": ne, "next_earn_src": "트레이딩뷰"} if ne else (f or {})


def ksic_label(ind, products="") -> str:
    """한국거래소 업종(표준산업분류) → 짧은 이름(넓은 업종은 주요 제품으로 세분)."""
    ind = str(ind or "").strip()
    if not ind or ind.lower() == "nan":
        return ""
    prod = str(products or "")
    for k, pat, lab in _KSIC_SPLIT:
        if ind == k and re.search(pat, prod):
            return lab
    if ind in KSIC_SHORT:
        return KSIC_SHORT[ind]
    for suf in (" 제조업", "제조업", "업"):
        if ind.endswith(suf) and len(ind) > len(suf) + 1:
            return ind[: -len(suf)].strip()
    return ind


def load_kr_desc(cache_dir) -> dict:
    """한국 전 종목 {종목코드: [짧은 업종명, 주요 제품]}. FinanceData 공개 캐시(한국거래소 상장법인 업종·주요제품)를
    하루 한 번 받고, 실패하면 30일 안의 지난 파일을 씁니다. 없으면 빈 dict."""
    today = dt.date.today()
    hit = _KIND.get("kr_desc")
    if hit and hit[0] == today:
        return hit[1]
    d = Path(cache_dir) / "sectors"
    d.mkdir(parents=True, exist_ok=True)
    fn = d / f"kr_desc_{today:%Y%m%d}.json"
    out = None
    if fn.exists():
        try:
            out = json.loads(fn.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out = None
    if out is None:
        err = None
        for i in range(0, 10):
            day = today - dt.timedelta(days=i)
            try:
                raw = read_csv_url(KRX_DESC.format(d=day.isoformat()), dtype={"Code": str})
            except Exception as e:  # noqa: BLE001
                err = e
                continue
            if raw is None or len(raw) < 500 or "Code" not in raw.columns:
                continue
            ic = "Industry" if "Industry" in raw.columns else ("Sector" if "Sector" in raw.columns else None)
            if ic is None:
                continue
            pc = raw["Products"] if "Products" in raw.columns else pd.Series([""] * len(raw), index=raw.index)
            out = {}
            for code, ind, prod in zip(raw["Code"].astype(str).str.zfill(6), raw[ic], pc):
                prod = "" if prod is None or (isinstance(prod, float) and np.isnan(prod)) else str(prod).strip()
                lab = ksic_label(ind, prod)
                if lab or prod:
                    out[code] = [lab, prod[:200]]
            if len(out) >= 500:
                _write_text_safe(fn, json.dumps(out, ensure_ascii=False))
                for old in sorted(d.glob("kr_desc_*.json"))[:-3]:
                    old.unlink(missing_ok=True)
                break
            out = None
        if out is None:
            detail("한국 세부 업종 받기 실패: %r", err, level=logging.WARNING)
            olds = [f for f in sorted(d.glob("kr_desc_*.json")) if f.name[8:16] >= f"{today - dt.timedelta(days=30):%Y%m%d}"]
            try:
                out = json.loads(olds[-1].read_text(encoding="utf-8")) if olds else {}
            except (OSError, ValueError):
                out = {}
    _KIND["kr_desc"] = (today, out)
    return out


def load_kr_industry(cache_dir) -> dict:
    """한국 전 종목 세부 업종 {종목코드: 짧은 업종명}(load_kr_desc에서)."""
    return {c: v[0] for c, v in load_kr_desc(cache_dir).items() if v and v[0]}


def industry_of(secmap: dict, indmap: dict, sym, market: str, code=None) -> str:
    """세부 업종(한글). 한국은 한국거래소 업종, 없으면 트레이딩뷰 산업을 한글로."""
    if market == "kr" and indmap:
        c = str(code if code is not None else sym).split(".")[0].zfill(6)
        if c in indmap:
            return indmap[c]
    v = secmap.get(_sector_key(sym)) if secmap else None
    if v and len(v) > 1 and v[1]:
        return INDUSTRY_KO.get(v[1], v[1])
    return ""


def theme_list(market: str, sym, secmap: dict, kdesc: dict, name: str = "") -> list:
    """종목의 테마 목록(대표 테마 먼저). 미국은 트레이딩뷰 산업 + 고른 종목, 한국은 업종·주요 제품·고른 종목."""
    if market == "kr":
        c = str(sym).split(".")[0].zfill(6)
        lab, prod = (kdesc.get(c) or ["", ""])[:2]
        return thm.themes_of("kr", c, label=lab, products=prod, name=name)
    v = secmap.get(_sector_key(sym)) if secmap else None
    return thm.themes_of("us", sym, industry_en=(v[1] if v and len(v) > 1 else ""))


def sector_of(secmap: dict, sym) -> tuple:
    v = secmap.get(_sector_key(sym)) if secmap else None
    return (v[0], v[1]) if v else (NO_SECTOR, "")


def sector_summary(secmap: dict, syms, indmap: dict | None = None, market: str = "us") -> dict | None:
    """기준 집합(유동성 통과 전 종목)의 섹터별·세부 업종별 종목 수. 후보 쏠림(우위) 계산의 분모."""
    if not secmap and not indmap:
        return None
    syms = list(syms)
    out = {}
    if secmap:
        cnt = collections.Counter(sector_of(secmap, s)[0] for s in syms)
        out.update({"base": dict(cnt.most_common()), "base_n": int(sum(cnt.values())), "src": "트레이딩뷰 섹터 분류"})
    ci = collections.Counter((industry_of(secmap, indmap or {}, s, market) or NO_SECTOR) for s in syms)
    out.update({"base_ind": dict(ci.most_common()), "base_ind_n": int(sum(ci.values())),
                "src_ind": "한국거래소 업종(주요 제품으로 세분)" if market == "kr" and indmap else "트레이딩뷰 산업 분류"})
    return out


def run_screen(uni: pd.DataFrame, panel: dict, idx: dict, fx: float, cfg,
               fund_fetcher=None, flow_fetcher=fetch_flows_kr) -> dict:
    market = cfg.market
    meta = uni.drop_duplicates("yf").set_index("yf", drop=False)
    cols = [c for c in panel["Close"].columns if c in meta.index]
    panel = {f: (panel[f][cols] if not panel[f].empty else panel[f]) for f in FIELDS}
    last, breadth, (C, H, L, V) = compute_cross_section(panel, year_bars(market))
    states = summarize_market(idx, cfg)
    exposure_cap = exposure_cap_for(market, states, cfg)

    if market == "us":
        liquid = (last["close"] >= cfg.min_price) & (last["avgvol50"] >= cfg.min_avg_vol)
    else:
        liquid = last["value50"] >= cfg.min_value * 1e8
    pool = last[last["tt"] & liquid].copy()
    equity = cfg.account / fx if market == "us" else cfg.account
    base_out = {"states": states, "breadth": breadth, "exposure_cap": exposure_cap, "fx": fx, "equity": equity,
                "pool": len(pool), "rs_all": last["rs"], "rs_raw_all": last["rs_raw"]}

    rows = []
    for sym, r in pool.iterrows():
        mk = meta.at[sym, "mkt"] if sym in meta.index else ""
        bk = bench_key(market, mk)
        bench = idx[bk]["df"]["Close"] if bk in idx else None
        sm = symbol_metrics(C[sym], H[sym], L[sym], V[sym], bench, cfg)
        if sm is None:
            continue
        row = {"yf": sym, **r.to_dict(), **sm}
        rows.append(derive_quality(row, cfg))
    if not rows:
        return {"table": pd.DataFrame(), **base_out}

    w = SCORE_WEIGHTS[market]
    for row in rows:
        row["pre_score"] = (w["rs"] * row["rs"] + w["setup"] * 100 * (int(row["q2"]) + int(row["q3"])) / 2
                            + w["prox"] * row["prox"])
    rows.sort(key=lambda x: x["pre_score"], reverse=True)
    funds = {}
    if not cfg.no_fundamentals and fund_fetcher is not None and cfg.fund_limit > 0:      # 직접 넘긴 조회 함수(시험용)
        todo = [x["yf"] for x in rows[:cfg.fund_limit]]
        log(f"  · 상위 {len(todo)}개 종목 실적 조회 중…(최대 약 2분)")
        progress(stage="실적", done=0, total=len(todo))
        funds = fetch_fundamentals_many(todo, fetcher=fund_fetcher)
    elif not cfg.no_fundamentals:
        import primary_data as pdx
        top = {x["yf"] for x in rows[:max(cfg.fund_limit, 0)]}
        primary = bool(pdx.sec_ua()) if market == "us" else bool(pdx.dart_key())
        if not primary:
            log("  · " + ("SEC 연락처(SEC_USER_AGENT)가 없어" if market == "us" else "DART 인증키(DART_API_KEY)가 없어")
                + " 원본 공시 대신 야후로 상위 종목 실적만 조회합니다")
        todo = [x["yf"] for x in rows] if primary else [x["yf"] for x in rows[:max(cfg.fund_limit, 0)]]
        src = ("SEC 공시" if market == "us" else "DART 공시") if primary else "야후 파이낸스"
        if todo:
            extra = f", 상위 {len(top)}개는 야후로 발표일·빈칸 보충" if primary and top else ""
            log(f"  · {len(todo)}개 종목 실적 조회 중({src}{extra}, 최대 약 {8 if primary else 2}분)")
            progress(stage="실적", done=0, total=len(todo))
            cache = Path(getattr(cfg, "cache", "screener_cache"))
            funds = fetch_fundamentals_many(
                todo, fetcher=lambda sym: (fetch_fund_combined(sym, market, cache, use_yahoo=sym in top)
                                           if (sym in top or not (market == "us" and pdx.SEC_BLOCK["why"])) else {}),
                workers=4, budget=480.0 if primary else 150.0, source=src, stop_on_streak=not primary)
    flows = {}
    if market == "kr" and flow_fetcher is not None:
        for x in rows[:cfg.fund_limit]:
            fl = flow_fetcher(x["yf"].split(".")[0])
            if fl:
                flows[x["yf"]] = fl

    try:
        secmap = load_sectors(market, Path(getattr(cfg, "cache", "screener_cache")))
    except Exception as e:  # noqa: BLE001
        detail("섹터 분류 실패: %r", e)
        secmap = {}
    today = breadth["date"]
    out_rows = []
    for r in rows:
        sym = r["yf"]
        m = meta.loc[sym] if sym in meta.index else pd.Series({"sym": sym, "name": sym, "mkt": "", "tv": sym, "yf": sym})
        st, st_label = stock_market_state(market, m.get("mkt", ""), states, cfg)
        f = with_next_earn(funds.get(sym, {}), secmap, m.get("sym", sym), market)
        out_rows.append(make_plan_row(r, m, f, flows.get(sym), st, st_label, cfg, equity, fx, today))
    table = pd.DataFrame(out_rows).sort_values("종합점수", ascending=False).reset_index(drop=True)
    table.insert(0, "순위", range(1, len(table) + 1))
    ne_n = int((table["다음실적발표"].astype(str).str.len() >= 10).sum()) if "다음실적발표" in table else 0
    detail("다음 실적 발표일 확보: %d/%d개", ne_n, len(table))
    indmap = {}
    if market == "kr":
        try:
            indmap = load_kr_industry(Path(getattr(cfg, "cache", "screener_cache")))
        except Exception as e:  # noqa: BLE001
            detail("한국 세부 업종 실패: %r", e)
    sec = [sector_of(secmap, x) for x in table["종목"]]
    table["섹터"] = [x[0] for x in sec]
    table["산업"] = [x[1] for x in sec]
    table["업종"] = [industry_of(secmap, indmap, x, market) for x in table["종목"]]
    kdesc = {}
    if market == "kr":
        try:
            kdesc = load_kr_desc(Path(getattr(cfg, "cache", "screener_cache")))
        except Exception as e:  # noqa: BLE001
            detail("한국 주요 제품 실패: %r", e)
    disp = {y: str(meta.at[y, "sym"]) if y in meta.index else str(y) for y in C.columns}
    nm = {y: str(meta.at[y, "name"]) if y in meta.index and "name" in meta.columns else disp[y] for y in C.columns}
    member = {y: theme_list(market, disp[y], secmap, kdesc, nm[y]) for y in C.columns}
    by_disp = {disp[y]: member[y] for y in C.columns}
    ths = [by_disp.get(str(x)) or theme_list(market, str(x), secmap, kdesc, "") for x in table["종목"]]
    table["테마"] = [x[0] if x else "" for x in ths]
    table["테마들"] = [" · ".join(x[:4]) for x in ths]
    base_syms = [meta.at[y, "sym"] if y in meta.index else y for y in last.index[liquid.fillna(False).astype(bool)]]
    base_out["sectors"] = sector_summary(secmap, base_syms, indmap, market)
    if base_out["sectors"] is not None or member:
        base_out["sectors"] = base_out["sectors"] or {}
        base_out["sectors"].update({"base_thm": thm.summary_counts([(by_disp.get(str(x)) or [""])[0] for x in base_syms]),
                                    "base_thm_n": len(base_syms)})
    try:
        tvmap = {y: str(meta.at[y, "tv"]) for y in C.columns if y in meta.index and "tv" in meta.columns}
        base_out["themes"] = thm.board(market, C, V, {y: (disp[y], nm[y]) for y in C.columns}, member,
                                       tt=last["tt"], cand={str(x) for x in table["종목"]}, tv=tvmap)
        detail("테마: %d개(구성 종목 %d개)", len(base_out["themes"]["themes"]), len(base_out["themes"]["stocks"]))
    except Exception as e:  # noqa: BLE001
        detail("테마 계산 실패: %r", e, level=logging.WARNING)
        base_out["themes"] = None
    allocate_portfolio(table, exposure_cap, cfg)
    return {"table": table, "funds": funds, **base_out}


def allocate_portfolio(table: pd.DataFrame, exposure_cap: float, cfg, used_weight: float = 0.0,
                       used_risk: float = 0.0, used_count: int = 0) -> None:
    """매수 범위·피벗 임박 종목을 점수순으로 종목 수·총 비중·총 위험 한도 안에 배정합니다."""
    table["포트폴리오"] = ""
    cum_w, cum_r, k = used_weight, used_risk, used_count
    for i, r in table.iterrows():
        if r["상태"] not in ("매수 범위", "피벗 임박") or r["총수량"] <= 0:
            continue
        if k >= cfg.max_positions:
            table.at[i, "포트폴리오"] = "종목 수 한도 초과"
            continue
        if cum_w + r["비중%"] > exposure_cap + 1e-9:
            table.at[i, "포트폴리오"] = f"총 비중 한도({exposure_cap:g}%) 초과"
            continue
        if cum_r + r["실제위험%"] > cfg.max_heat + 1e-9:
            table.at[i, "포트폴리오"] = f"총 위험 한도({cfg.max_heat:g}%) 초과"
            continue
        k += 1
        cum_w += r["비중%"]
        cum_r += r["실제위험%"]
        table.at[i, "포트폴리오"] = f"편입 {k} (누적 {cum_w:.0f}% / 위험 {cum_r:.1f}%)"


# ─────────────────────────────── 출력 ───────────────────────────────
def market_report(result: dict, cfg) -> str:
    b = result["breadth"]
    lines = [f"[시장 상태] 기준일 {b['date']}"]
    for key, s in result["states"].items():
        extra = []
        if s.get("dd") is not None:
            extra.append(f"분산일 {s['dd']}개(25일)")
        if s.get("ftd"):
            extra.append(f"최근 FTD {s['ftd']}")
        if s.get("recover"):
            extra.append(f"FTD 없이 회복 {s['recover']}")
        if s.get("above50") is not None:
            extra.append("50일선 " + ("위" if s["above50"] else "아래"))
        if s.get("drawdown") is not None:
            extra.append(f"3개월 고점 대비 {s['drawdown'] * 100:+.1f}%")
        mult, cap = state_rules(s["state"])
        lines.append(f"  {s.get('label', key)}: {s['state']}  → 위험 계수 {mult:g}, 총 비중 상한 {cap:g}%"
                     + (f"  ({', '.join(extra)})" if extra else "") + (f" [{s['method']}]" if s.get("method") else ""))
    chg = b["tt_now"] - b["tt_20d"]
    lines.append(f"  트렌드 템플릿 통과: {b['tt_now']:,}개 / 분석 {b['universe']:,}개 (20거래일 전 {b['tt_20d']:,}개, {chg:+,})"
                 + "  ← 늘면 주도주가 생기는 중, 줄면 비중 축소 신호")
    if np.isfinite(b["above200"]):
        lines.append(f"  200일선 위 종목 비율: {b['above200']:.0f}%")
    lines.append(f"  유동성 통과 + 템플릿 통과 후보: {result['pool']:,}개")
    if cfg.market == "us":
        lines.append(f"  환율 {result['fx']:,.1f}원/달러 · 계좌 {cfg.account:,.0f}원 = ${result['equity']:,.0f}")
    else:
        lines.append(f"  계좌 {cfg.account:,.0f}원")
    lines.append(f"  기본 위험 {cfg.risk:g}% · 계좌 상태 '{cfg.phase}'(×{PHASE_MULT[cfg.phase]:g}) · 최대 손절 {cfg.max_stop:g}%"
                 f" · 최대 {cfg.max_positions}종목 · 총 위험 한도 {cfg.max_heat:g}%")
    return "\n".join(lines)


def _write_text_safe(path: Path, text: str, encoding: str = "utf-8") -> Path:
    """파일을 씁니다. 엑셀 등에서 열려 있어 잠겨 있으면 이름 뒤에 (2), (3)…을 붙여 저장합니다."""
    for k in range(0, 6):
        target = path if k == 0 else path.with_name(f"{path.stem}({k + 1}){path.suffix}")
        try:
            target.write_text(text, encoding=encoding)
            if k:
                log(f"  · {path.name} 파일이 다른 프로그램(엑셀 등)에서 열려 있어 {target.name}(으)로 저장했습니다")
            return target
        except PermissionError:
            continue
    raise PermissionError(f"{path} 파일을 쓸 수 없습니다(다른 프로그램에서 열려 있음)")


def write_outputs(result: dict, cfg, out_dir: Path) -> dict:
    """결과를 파일로 저장하고 저장한 경로를 돌려줍니다."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    table = result["table"]
    stamp = f"{result['breadth']['date']:%Y%m%d}_{cfg.market}"
    rep = market_report(result, cfg)
    log("\n" + rep, screen=False)
    saved = {"report": _write_text_safe(out_dir / f"{stamp}_시장상태.txt", rep + "\n")}
    if table.empty:
        log("\n오늘은 조건을 통과한 종목이 없습니다. 시장이 약할 때는 자연스러운 결과입니다.")
        return saved
    csv_text = table[[c for c in table.columns if not str(c).startswith("_")]].to_csv(index=False)
    saved["csv"] = _write_text_safe(out_dir / f"{stamp}_후보.csv", csv_text, encoding="utf-8-sig")
    if result.get("sectors"):
        saved["sectors"] = _write_text_safe(out_dir / f"{stamp}_섹터.json", json.dumps(result["sectors"], ensure_ascii=False))
    act = table[table["상태"].isin(["매수 범위", "피벗 임박"]) & (table["등급"] != "D")]
    cols = ["순위", "종목", "종목명", "등급", "종합점수", "RS등급", "수축(%)", "피벗", "피벗대비%", "상태",
            "손절가", "손절폭%", "위험%", "총수량", "비중%", "포트폴리오"]
    log(f"\n[지금 볼 종목] 피벗 근처·매수 범위, 등급 C 이상: {len(act)}개", screen=False)
    if len(act):
        log(act[cols].head(cfg.top).to_string(index=False), screen=False)
    log(f"\n[관심 상위 {min(cfg.top, len(table))}개] 종합점수 순", screen=False)
    log(table[["순위", "종목", "종목명", "등급", "종합점수", "RS등급", "52주고가대비%", "수축(%)", "상태", "실적점수"]]
        .head(cfg.top).to_string(index=False), screen=False)
    order = pd.concat([act, table[~table.index.isin(act.index)]]).head(100)
    saved["tv"] = _write_text_safe(out_dir / f"{stamp}_tradingview.txt", ",".join(order["TV심볼"].astype(str)))
    log(f"\n저장: {saved['csv']}\n      {saved['tv']}  (TradingView 관심목록 가져오기용)")
    return saved


def main(argv=None) -> None:
    cfg = parse_args(argv)
    t0 = time.time()
    out_dir = Path(cfg.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(cfg.cache)
    cache_dir.mkdir(parents=True, exist_ok=True)
    _RT["yf_cache"] = str(cache_dir / "yfinance")
    lp = setup_runtime(out_dir.parent / "logs" if out_dir.parent != Path(".") else Path("logs"))
    log(f"추세추종 스크리너 v{VERSION} — {'미국' if cfg.market == 'us' else '한국'} 시장  (상세 기록: {lp})")
    log("1) 종목 목록")
    uni = load_universe(cfg.market, cache_dir)
    uni = apply_ticker_filter(uni, cfg)
    log(f"  · {len(uni):,}개 종목")
    log("2) 가격 데이터")
    panel = load_prices(uni, cfg, cache_dir)
    log("3) 지수·환율")
    idx = load_indexes(cfg, cache_dir)
    fx = get_usdkrw(cfg) if cfg.market == "us" else 1.0
    log("4) 분석")
    result = run_screen(uni, panel, idx, fx, cfg)
    write_outputs(result, cfg, out_dir)
    log(f"\n완료 ({time.time() - t0:.0f}초). 투자 권유가 아니며, 주문 전 차트로 꼭 확인하세요.")


if __name__ == "__main__":
    code = 0
    try:
        main()
    except KeyboardInterrupt:
        console("\n중단했습니다.")
        code = 130
    except Exception as e:  # noqa: BLE001
        _FLOG.error("스크리너 오류", exc_info=True)
        console(f"\n오류: {e}" + (f"\n(자세한 기록: {_RT['log_path']})" if _RT.get("log_path") else ""))
        code = 1
    flush_console()
    sys.exit(code)
