#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
추세추종 터미널 v4.0 — 스크리너 + 차트 지표 + 비중 계산을 한 화면에서 (PC·휴대폰, 웹앱 설치 가능)

실행
  python trend_app.py                → 브라우저에서 http://127.0.0.1:8050 이 열립니다
  python trend_app.py --port 9000    → 다른 포트로
  python trend_app.py --local-only   → 휴대폰 접속을 막고 이 컴퓨터에서만

필요한 것
  pip install -r requirements.txt
  같은 폴더에 trend_screener.py 와 static 폴더가 있어야 합니다.

모든 계산(트렌드 템플릿, RS, VCP 수축·피벗·손절, 시장 상태, 비중, 보유 신호)은 이 파이썬 프로그램이 하고,
브라우저는 결과를 그리기만 합니다. 데이터는 이 컴퓨터의 trend_data 폴더에 저장되며 외부로 보내지 않습니다.
휴대폰 등 다른 기기에서 열 때는 접속 키가 있어야 합니다(화면의 '휴대폰' 버튼).
투자 권유가 아닙니다. 주문 전 직접 확인하세요.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import types
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

try:
    import trend_screener as ts   # 가장 먼저: 윈도우 한글 사용자 폴더용 인증서 경로 준비
    import numpy as np
    import pandas as pd
    import pyarrow  # noqa: F401
    import requests  # noqa: F401
    import yfinance  # noqa: F401
except ImportError as _e:   # 실행 파일(run_windows.bat)이 종료 코드 3을 보고 자동 설치합니다
    print(f"필요한 패키지가 없습니다({getattr(_e, 'name', _e)}).\n"
          "이 폴더에서 아래 명령을 실행한 뒤 다시 시작하세요:\n  python -m pip install -r requirements.txt")
    sys.exit(3)

VERSION = "4.5.2"
STATIC = APP_DIR / "static"
DATA = APP_DIR / "trend_data"
OUT = DATA / "output"
CACHE = DATA / "cache"
LOGS = DATA / "logs"
SETTINGS_FILE = DATA / "settings.json"
POS_FILE = DATA / "positions.json"
KEY_FILE = DATA / "access_key.txt"
MARKETS = ("us", "kr", "crypto")
MARKET_NAME = {"us": "미국", "kr": "한국", "crypto": "코인"}
RE_DIR = DATA / "realestate"           # 부동산 계산 결과(results.json, c/코드.json)
SCAN_KEYS = MARKETS + ("re",)          # 스캔 상태를 따로 관리하는 시장(부동산 포함)
USD_MARKETS = ("us", "crypto")
KEY_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CLOUD = os.environ.get("TT_CLOUD") == "1"          # 클라우드(Hugging Face Space)에서 실행 중
KST = dt.timezone(dt.timedelta(hours=9))   # 헷갈리는 글자(0·O·1·I·L) 뺌

DEFAULTS = {
    "account": 50_000_000, "fx": 0, "risk": 1.0, "phase": "보통",
    "max_stop": 8.0, "min_stop": 3.0, "stop_buffer": 0.5, "pyramid": True,
    "max_positions": 6, "max_heat": 6.0, "cap_us": 25.0, "cap_kospi": 20.0, "cap_kosdaq": 12.5,
    "cap_crypto": 10.0, "crypto_max_stop": 15.0, "crypto_min_value": 1.0,
    "market_state": "자동", "min_price": 10.0, "min_avg_vol": 300000, "min_value": 50.0,
    "fundamentals": True, "fund_limit": 60, "buy_zone": 5.0, "near_zone": 5.0,
    "breakout_vol": 40.0, "dry": 0.8, "source": "auto",
}
NUM_KEYS = [k for k, v in DEFAULTS.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
LIMITS = {"account": (0, 1e13), "fx": (0, 5000), "risk": (0.05, 2.5), "max_stop": (1, 20), "min_stop": (0.5, 10),
          "stop_buffer": (0, 5), "max_positions": (1, 50), "max_heat": (0.5, 50), "cap_us": (1, 100),
          "cap_kospi": (1, 100), "cap_kosdaq": (1, 100), "min_price": (0, 1e5), "min_avg_vol": (0, 1e9),
          "cap_crypto": (1, 100), "crypto_max_stop": (1, 40), "crypto_min_value": (0, 1e4),
          "min_value": (0, 1e5), "fund_limit": (0, 300), "buy_zone": (0, 20), "near_zone": (0, 20),
          "breakout_vol": (0, 500), "dry": (0.1, 2)}


# ─────────────────────────────── 공통 ───────────────────────────────
def clean(o):
    """JSON으로 보낼 수 있게 numpy·NaN·날짜를 정리합니다(NaN → null)."""
    if o is None or o is pd.NaT:
        return None
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [clean(v) for v in o]
    if isinstance(o, np.ndarray):
        return [clean(v) for v in o.tolist()]
    if isinstance(o, pd.Series):
        return clean(o.to_dict())
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, (float, np.floating)):
        f = float(o)
        return f if math.isfinite(f) else None
    if isinstance(o, (pd.Timestamp, dt.datetime, dt.date)):
        return o.isoformat()[:10]
    if isinstance(o, Path):
        return str(o)
    try:
        if pd.isna(o):
            return None
    except (TypeError, ValueError):
        pass
    return o


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        ts.detail("설정 파일 읽기 실패 %s: %r", path, e)
        try:   # 깨진 파일은 보관해 두고 기본값으로 시작
            path.replace(path.with_name(path.name + f".broken-{int(time.time())}"))
        except OSError:
            pass
        return default


def save_json(path: Path, obj) -> None:
    ts.write_bytes_safe(path, json.dumps(clean(obj), ensure_ascii=False, indent=2).encode("utf-8"))
    SYNC.mark(path)


class CloudSync:
    """클라우드 모드: 보유·설정·접속 키·마지막 스캔 결과를 비공개 Hugging Face 데이터셋에 보관합니다.
    무료 서버는 쉬었다 깨어나면 디스크가 비워지므로, 시작할 때 내려받고 바뀔 때마다 올립니다."""
    KEEP = ("settings.json", "positions.json", "access_key.txt")

    def __init__(self):
        self.api = None
        self.repo = None
        self.pending: set = set()
        self.lock = threading.Lock()
        self.ev = threading.Event()

    def start(self) -> None:
        tok = os.environ.get("HF_TOKEN")
        if not (CLOUD and tok):
            if CLOUD:
                ts.console("  ! HF_TOKEN 비밀값이 없어 보유·설정이 서버가 쉴 때마다 지워집니다(README 참고)")
            return
        try:
            from huggingface_hub import HfApi, hf_hub_download
            api = HfApi(token=tok)
            user = api.whoami()["name"]
            repo = os.environ.get("TT_DATA_REPO") or f"{user}/trend-terminal-data"
            api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
            n = 0
            for name in api.list_repo_files(repo, repo_type="dataset"):
                if name in self.KEEP or (name.startswith("output/") and name.endswith((".csv", ".txt"))):
                    src = hf_hub_download(repo, name, repo_type="dataset", token=tok)
                    dest = DATA / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
                    n += 1
            self.api, self.repo = api, repo
            threading.Thread(target=self._loop, daemon=True, name="cloudsync").start()
            ts.console(f"  · 보유·설정 보관소: {repo}(비공개), 불러온 파일 {n}개")
        except Exception as e:  # noqa: BLE001
            ts._FLOG.exception("클라우드 보관소 연결 실패")
            ts.console(f"  ! 클라우드 보관소에 연결하지 못했습니다({ts._short_err(e)}). 토큰이 '쓰기(Write)' 권한인지 확인하세요.")

    def mark(self, path) -> None:
        if not self.api:
            return
        try:
            rel = Path(path).resolve().relative_to(DATA.resolve()).as_posix()
        except ValueError:
            return
        with self.lock:
            self.pending.add(rel)
        self.ev.set()

    def _loop(self) -> None:
        while True:
            self.ev.wait()
            time.sleep(4)
            self.ev.clear()
            with self.lock:
                todo, self.pending = self.pending, set()
            for rel in sorted(todo):
                for attempt in range(3):
                    try:
                        f = DATA / rel
                        if f.exists():
                            self.api.upload_file(path_or_fileobj=f.read_bytes(), path_in_repo=rel, repo_id=self.repo,
                                                 repo_type="dataset", commit_message=f"update {rel}")
                        break
                    except Exception as e:  # noqa: BLE001
                        ts.detail("보관소 올리기 실패 %s: %r", rel, e, level=30)
                        time.sleep(5 * (attempt + 1))


SYNC = CloudSync()


def cfg_for(market: str, s: dict):
    max_stop = s.get("crypto_max_stop", 15.0) if market == "crypto" else s["max_stop"]
    argv = ["--market", market, "--account", str(s["account"]), "--risk", str(s["risk"]), "--phase", str(s["phase"]),
            "--max-stop", str(max_stop), "--min-stop", str(s["min_stop"]), "--stop-buffer", str(s["stop_buffer"]),
            "--max-positions", str(int(s["max_positions"])), "--max-heat", str(s["max_heat"]),
            "--cap-us", str(s["cap_us"]), "--cap-kospi", str(s["cap_kospi"]), "--cap-kosdaq", str(s["cap_kosdaq"]),
            "--cap-crypto", str(s.get("cap_crypto", 10.0)), "--crypto-min-value", str(s.get("crypto_min_value", 1.0)),
            "--min-price", str(s["min_price"]), "--min-avg-vol", str(s["min_avg_vol"]), "--min-value", str(s["min_value"]),
            "--fund-limit", str(int(s["fund_limit"])), "--buy-zone", str(s["buy_zone"]), "--near-zone", str(s["near_zone"]),
            "--breakout-vol", str(s["breakout_vol"]), "--dry", str(s["dry"]), "--out", str(OUT), "--cache", str(CACHE)]
    if s.get("fx"):
        argv += ["--fx", str(s["fx"])]
    if not s.get("pyramid", True):
        argv.append("--no-pyramid")
    if not s.get("fundamentals", True):
        argv.append("--no-fundamentals")
    if s.get("market_state") and s["market_state"] != "자동":
        argv += ["--market-state", s["market_state"]]
    if s.get("source") in ("auto", "yahoo", "public"):
        argv += ["--source", s["source"]]
    return ts.parse_args(argv)


def series_points(times, arr, digits=4, colors=None):
    out = []
    for i, (t, x) in enumerate(zip(times, arr)):
        if x is None or not np.isfinite(x):
            out.append({"time": t})
        else:
            p = {"time": t, "value": round(float(x), digits)}
            if colors is not None and colors[i]:
                p["color"] = colors[i]
            out.append(p)
    return out


def friendly(e: Exception) -> str:
    """화면에 보여 줄 짧은 오류 문장."""
    if isinstance(e, (RuntimeError, ValueError, PermissionError)) and str(e):
        return str(e)
    return ts._short_err(e)


def lan_addresses() -> list:
    """같은 네트워크의 다른 기기가 접속할 주소 후보(사설 IP·Tailscale). 인터넷에 실제로 쓰는 어댑터의 주소가 맨 앞."""
    primary, ips = None, set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("10.255.255.255", 1))      # 실제로 보내지는 않음. 기본 경로의 내 주소만 알아냄
        primary = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    if primary:
        ips.add(primary)
    out = []
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local:
            continue
        if a in ipaddress.ip_network("100.64.0.0/10"):
            out.append({"ip": ip, "kind": "tailscale"})
        elif a.is_private:
            out.append({"ip": ip, "kind": "lan"})

    def rank(x):
        ip = x["ip"]
        virtual = ip.startswith("172.") and ipaddress.ip_address(ip) in ipaddress.ip_network("172.16.0.0/12")
        return (x["kind"] != "lan", ip != primary, virtual, not ip.startswith("192.168."), ip)
    return sorted(out, key=rank)


KEYS_PATH = DATA / "keys.json"


def load_keys() -> dict:
    """원본 공시 연결 정보(SEC 연락처 이메일, DART 인증키). 이 PC에만 저장. 환경변수가 있으면 그쪽이 우선."""
    k = load_json(KEYS_PATH, {}) if KEYS_PATH.exists() else {}
    if not isinstance(k, dict):
        k = {}
    if k.get("sec_email") and not os.environ.get("SEC_USER_AGENT"):
        os.environ["SEC_USER_AGENT"] = f"TrendTerminal {k['sec_email']}"
    if k.get("dart_key") and not os.environ.get("DART_API_KEY"):
        os.environ["DART_API_KEY"] = k["dart_key"]
    if k.get("molit_key") and not os.environ.get("MOLIT_API_KEY"):
        os.environ["MOLIT_API_KEY"] = k["molit_key"]
    return k


def save_keys(body: dict) -> dict:
    k = load_keys()
    email = str(body.get("sec_email", k.get("sec_email", "")) or "").strip()
    dart = re.sub(r"[^0-9A-Za-z]", "", str(body.get("dart_key", k.get("dart_key", "")) or ""))
    molit = re.sub(r"\s", "", str(body.get("molit_key", k.get("molit_key", "")) or ""))
    if "%" in molit:
        import urllib.parse as _up
        molit = _up.unquote(molit)
    if molit and not re.fullmatch(r"[A-Za-z0-9+/=]{20,200}", molit):
        raise ValueError("공공데이터포털 인증키 형식이 아닙니다(마이페이지의 일반 인증키를 그대로 붙여 넣으세요)")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("이메일 형식이 아닙니다")
    if dart and len(dart) != 40:
        raise ValueError("DART 인증키는 영문·숫자 40자입니다")
    save_json(KEYS_PATH, {"sec_email": email, "dart_key": dart, "molit_key": molit})
    os.environ.pop("MOLIT_API_KEY", None) if not molit else os.environ.__setitem__("MOLIT_API_KEY", molit)
    os.environ.pop("SEC_USER_AGENT", None) if not email else os.environ.__setitem__("SEC_USER_AGENT", f"TrendTerminal {email}")
    os.environ.pop("DART_API_KEY", None) if not dart else os.environ.__setitem__("DART_API_KEY", dart)
    return keys_status()


def keys_status() -> dict:
    import primary_data as pdx
    k = load_json(KEYS_PATH, {}) if KEYS_PATH.exists() else {}
    return {"sec": bool(pdx.sec_ua()), "dart": bool(pdx.dart_key()),
            "sec_email": (k or {}).get("sec_email", ""), "dart_set": bool((k or {}).get("dart_key")),
            "molit": bool(os.environ.get("MOLIT_API_KEY")), "molit_set": bool((k or {}).get("molit_key"))}


def load_access_key() -> str:
    env = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("TT_ACCESS_KEY", "")).upper()
    if len(env) >= 6:
        return env
    try:
        k = KEY_FILE.read_text(encoding="utf-8").strip().upper()
        if re.fullmatch(r"[A-Z0-9]{8,32}", k):
            return k
    except OSError:
        pass
    k = "".join(secrets.choice(KEY_ALPHABET) for _ in range(8))
    try:
        ts.write_bytes_safe(KEY_FILE, k.encode())
        SYNC.mark(KEY_FILE)
    except OSError:
        pass
    return k


# ─────────────────────────────── 앱 상태 ───────────────────────────────
class App:
    def __init__(self):
        self.lock = threading.RLock()
        self.settings = {**DEFAULTS, **{k: v for k, v in load_json(SETTINGS_FILE, {}).items() if k in DEFAULTS}}
        pos = load_json(POS_FILE, [])
        self.positions = pos if isinstance(pos, list) else []
        self.uni: dict = {}
        self.idx: dict = {}
        self.fx_cache = None
        self.ohlcv_cache: dict = {}
        self.fund_cache: dict = {}
        self.scan_busy = threading.Lock()
        self.once = collections.defaultdict(threading.Lock)   # 같은 자료를 두 스레드가 동시에 받지 않게
        self.scanning: str | None = None
        self.activity = {"msg": "", "t": 0.0}
        self.key = load_access_key()
        self.port = 0
        self.host = "127.0.0.1"
        self.srv = None
        self.fails: dict = {}
        self.scan = {m: {"running": False, "log": [], "error": None, "result": None, "table": None, "panel": None,
                         "date": None, "finished": None, "report": "", "source": "", "progress": {}, "started": None}
                     for m in SCAN_KEYS}
        self._load_last_results()
        try:
            r = json.loads((RE_DIR / "results.json").read_text(encoding="utf-8"))
            self.scan["re"].update(date=r.get("date"), source="저장된 결과")
        except (OSError, ValueError):
            pass

    def note(self, msg: str) -> None:
        m = str(msg).strip()
        if m:
            self.activity = {"msg": m.splitlines()[-1][:200], "t": time.time()}

    # ── 저장된 마지막 스캔 결과 ──
    def _load_last_results(self):
        for m in MARKETS:
            files = sorted(OUT.glob(f"*_{m}_후보*.csv"), key=lambda f: (f.name.split("_")[0], f.stat().st_mtime))
            for f in reversed(files):
                try:
                    t = pd.read_csv(f, dtype={"종목": str})
                    d = f.name.split("_")[0]
                    rep = OUT / f"{d}_{m}_시장상태.txt"
                    self.scan[m].update(table=t, date=f"{d[:4]}-{d[4:6]}-{d[6:]}", source="저장된 결과",
                                        report=rep.read_text(encoding="utf-8") if rep.exists() else "")
                    break
                except Exception as e:  # noqa: BLE001
                    ts.detail("저장된 결과 읽기 실패 %s: %r", f, e)

    # ── 데이터 묶음 ──
    def universe(self, market: str) -> pd.DataFrame:
        today = dt.date.today()
        with self.once["uni-" + market]:
            with self.lock:
                hit = self.uni.get(market)
                if hit and hit[0] == today:
                    return hit[1]
            df = ts.load_universe(market, CACHE)
            with self.lock:
                self.uni[market] = (today, df)
            return df

    def index_bundle(self, market: str):
        with self.once["idx-" + market]:
            now = time.time()
            with self.lock:
                hit = self.idx.get(market)
                if hit and hit[0] == dt.date.today() and (hit[1] or now - hit[3] < 900):
                    return hit[1], hit[2]
            cfg = cfg_for(market, self.settings)
            idx = ts.load_indexes(cfg, CACHE)
            states = ts.summarize_market(idx, cfg)
            with self.lock:
                self.idx[market] = (dt.date.today(), idx, states, now)
            return idx, states

    def fx_rate(self) -> float:
        if self.settings.get("fx"):
            return float(self.settings["fx"])
        with self.once["fx"]:
            now = time.time()
            hit = self.fx_cache
            if hit and hit[0] == dt.date.today() and (hit[2] or now - hit[3] < 900):
                return hit[1]
            v = ts.get_usdkrw(types.SimpleNamespace(fx=None))
            self.fx_cache = (dt.date.today(), v, v != 1400.0, now)
            return v

    # ── 종목 찾기 ──
    def resolve(self, market: str, q: str) -> dict:
        q = (q or "").strip()
        if not q:
            raise ValueError("종목을 입력하세요")
        try:
            uni = self.universe(market)
        except Exception as e:  # noqa: BLE001
            ts.detail("종목 목록 없음: %r", e)
            uni = None
        if market == "crypto":
            key = q.upper().split(":")[-1].replace("/", "").replace("-", "")
            base = key[:-4] if key.endswith("USDT") and len(key) > 4 else key
            if uni is not None:
                hit = uni[uni["sym"].str.upper() == base]
                if len(hit) == 0:
                    hit = uni[uni["name"].str.upper() == q.upper()]
                if len(hit):
                    return {k: str(v) for k, v in hit.iloc[0].to_dict().items()}
            if not re.fullmatch(r"[A-Z0-9]{1,15}", base):
                raise ValueError(f"'{q}' 코인을 찾지 못했습니다")
            return {"sym": base, "name": base, "mkt": "CRYPTO", "yf": base + "USDT", "tv": f"BINANCE:{base}USDT", "exch": "BINANCE"}
        if market == "us":
            key = q.upper().replace("-", ".").split(":")[-1]
            if uni is not None:
                hit = uni[uni["sym"].str.upper() == key]
                if len(hit) == 0:
                    hit = uni[uni["name"].str.upper() == q.upper()]
                if len(hit):
                    return {k: str(v) for k, v in hit.iloc[0].to_dict().items()}
            if not re.fullmatch(r"[A-Z0-9.^=]{1,12}", key):
                raise ValueError(f"'{q}' 종목을 찾지 못했습니다")
            return {"sym": key, "name": key, "mkt": "US", "yf": key.replace(".", "-"), "tv": key, "exch": ""}
        code = q.upper().split(":")[-1].split(".")[0]
        if uni is not None:
            hit = uni[uni["sym"] == code.zfill(6)] if re.fullmatch(r"[0-9A-Z]{1,6}", code) else uni.iloc[0:0]
            if len(hit) == 0:
                hit = uni[uni["name"] == q]
            if len(hit) == 0:
                cand = uni[uni["name"].str.contains(q, regex=False)]
                hit = cand if len(cand) == 1 else hit
            if len(hit):
                return {k: str(v) for k, v in hit.iloc[0].to_dict().items()}
        if not re.fullmatch(r"[0-9A-Z]{6}", code.zfill(6)):
            raise ValueError(f"'{q}' 종목을 찾지 못했습니다. 종목 코드 6자리로 검색해 보세요")
        code = code.zfill(6)
        return {"sym": code, "name": code, "mkt": "", "yf": code + ".KS", "tv": "KRX:" + code, "exch": "KRX"}

    def search(self, market: str, q: str) -> list:
        q = (q or "").strip()
        if not q:
            return []
        try:
            uni = self.universe(market)
        except Exception:  # noqa: BLE001
            return []
        u = q.upper()
        a = uni[uni["sym"].str.upper().str.startswith(u)]
        b = uni[uni["name"].str.upper().str.contains(u, regex=False)]
        res = pd.concat([a.sort_values("sym", key=lambda s: s.str.len()), b]).drop_duplicates("sym").head(12)
        return [{k: str(v) for k, v in r.items()} for r in res[["sym", "name", "mkt"]].to_dict("records")]

    def ohlcv(self, market: str, meta: dict) -> pd.DataFrame:
        today = dt.date.today()
        key = (market, meta["yf"])
        with self.lock:
            hit = self.ohlcv_cache.get(key)
            if hit and hit[0] == today and time.time() - hit[2] < 3 * 3600:
                return hit[1]
        panel = self.scan[market].get("panel")
        df = None
        if market in USD_MARKETS and panel is not None and meta["yf"] in panel["Close"].columns:
            df = pd.DataFrame({f: panel[f][meta["yf"]] for f in ts.FIELDS if meta["yf"] in panel[f].columns})
            df = df.dropna(subset=["Close"])
            if len(df) < 260:
                df = None
        if df is None:
            start = (today - dt.timedelta(days=760)).isoformat()
            tries = [meta["yf"]]
            if market == "kr" and not meta.get("mkt"):
                tries.append(meta["sym"] + ".KQ")
            for y in tries:
                p = ts.load_symbol_history(market, y, start, CACHE, self.settings.get("source", "auto"))
                if y in ts._got(p):
                    df = pd.DataFrame({f: p[f][y] for f in ts.FIELDS if y in p[f].columns}).dropna(subset=["Close"])
                    meta["yf"] = y
                    if market == "kr" and not meta.get("mkt"):
                        meta["mkt"] = "KOSPI" if y.endswith(".KS") else "KOSDAQ"
                    break
        if df is None or df.empty:
            raise RuntimeError(f"{meta['sym']} 시세를 받지 못했습니다. 종목 코드를 확인하거나 잠시 후 다시 시도하세요.")
        df.index = pd.to_datetime(df.index)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        with self.lock:
            self.ohlcv_cache[key] = (today, df, time.time())
            if len(self.ohlcv_cache) > 400:
                for k in list(self.ohlcv_cache)[:100]:
                    self.ohlcv_cache.pop(k, None)
        return df

    def rs_lookup(self, market: str, yf_sym: str, sym: str, raw: float):
        res = self.scan[market].get("result")
        if res is not None:
            rs_all = res.get("rs_all")
            if rs_all is not None and yf_sym in rs_all.index and np.isfinite(rs_all[yf_sym]):
                return float(rs_all[yf_sym]), "유니버스 순위"
            raw_all = res.get("rs_raw_all")
            if raw_all is not None and np.isfinite(raw):
                ra = raw_all.dropna()
                if len(ra) > 50:
                    return float(round((ra < raw).mean() * 98 + 1)), "유니버스 대비"
        t = self.scan[market].get("table")
        if t is not None and "RS등급" in t.columns:
            hit = t[t["종목"].astype(str) == str(sym)]
            if len(hit) and pd.notna(hit.iloc[0]["RS등급"]):
                return float(hit.iloc[0]["RS등급"]), "저장된 스캔"
        return None, "근사(RS선)"

    # ── 차트와 지표 ──
    def build_chart(self, market: str, q: str) -> dict:
        meta = self.resolve(market, q)
        df = self.ohlcv(market, meta)
        if len(df) < 30:
            raise RuntimeError(f"{meta['sym']}: 시세가 {len(df)}일치뿐이라 분석할 수 없습니다(신규 상장 등)")
        s = self.settings
        cfg = cfg_for(market, s)
        try:
            idx, states = self.index_bundle(market)
        except Exception as e:  # noqa: BLE001
            ts.detail("지수 묶음 실패: %r", e)
            idx, states = {}, {}
        mk = meta.get("mkt", "")
        bk = ts.bench_key(market, mk)
        bench = idx[bk]["df"]["Close"] if bk in idx else None
        c = df["Close"].astype(float)
        h = df["High"].astype(float).fillna(c) if "High" in df else c
        lo = df["Low"].astype(float).fillna(c) if "Low" in df else c
        o = df["Open"].astype(float).fillna(c) if "Open" in df else c
        v = df["Volume"].astype(float).fillna(0) if "Volume" in df else c * 0
        yb = ts.year_bars(market)
        fr = ts.tt_frames(c, h, lo, yb)
        rs, rs_src = self.rs_lookup(market, meta["yf"], meta.get("sym", ""), float(fr["rs_raw"].iloc[-1]))
        r = {"close": float(c.iloc[-1]), "prev_close": float(c.iloc[-2]) if len(c) > 1 else np.nan,
             "hi52": float(fr["hi52"].iloc[-1]), "lo52": float(fr["lo52"].iloc[-1]),
             "ret1m": float(c.iloc[-1] / c.iloc[-(round(yb / 12) + 1)] - 1) if len(c) > round(yb / 12) + 1 else np.nan,
             "price_ok": bool(fr["price_ok"].iloc[-1]), "rs": rs, "rs_src": rs_src}
        for k, ser in fr["cond"].items():
            r[k] = bool(ser.iloc[-1])
        fx = self.fx_rate() if market in USD_MARKETS else 1.0
        equity = cfg.account / fx if market in USD_MARKETS else cfg.account
        st, st_label = ts.stock_market_state(market, mk, states, cfg)
        hit = self.fund_cache.get((market, meta["yf"]))
        if hit is None and (ts.primary_ready(market)):
            try:                                           # 원본 공시는 빨라서 차트를 열 때 같이 받아 등급에 반영
                self.fund(market, q, yahoo=False, wait=8.0)
            except Exception as e:  # noqa: BLE001
                ts.detail("차트용 실적 조회 실패: %r", e)
            hit = self.fund_cache.get((market, meta["yf"]))
        f = (hit or (None, {}))[1]
        sm = ts.symbol_metrics(c, h, lo, v, bench, cfg)
        plan = None
        if sm is not None:
            r.update(sm)
            ts.derive_quality(r, cfg)
            r["tt_count"] = sum(int(r[k]) for k in fr["cond"]) + int(r["rs_ok"])
            plan = ts.make_plan_row(r, meta, f, None, st, st_label, cfg, equity, fx, c.index[-1].date())
        else:
            r["rs_ok"] = False
            r["tt_count"] = sum(int(r[k]) for k in fr["cond"])

        # ── 차트 시리즈 ──
        times = [d.strftime("%Y-%m-%d") for d in c.index]
        dig = 2 if market == "us" else 0
        pr = 4
        if market == "crypto":
            import crypto_data as cd
            dig = cd.price_digits(float(c.iloc[-1]))
            pr = max(4, dig + 2)
        candles = [{"time": t, "open": round(a, pr), "high": round(b, pr), "low": round(cc, pr), "close": round(d, pr)}
                   for t, a, b, cc, d in zip(times, o.values, h.values, lo.values, c.values)]
        up = c.values >= np.r_[c.values[0], c.values[:-1]]
        vol = [{"time": t, "value": float(x), "up": bool(u)} for t, x, u in zip(times, v.values, up)]
        # 장중(미완성) 봉: 분석·신호엔 쓰지 않고 차트에만 흐리게 그립니다
        live = None
        pb = ts.partial_bar(market, meta["yf"])
        if pb and pb["date"] > times[-1]:
            candles.append({"time": pb["date"], "open": round(pb["open"], pr), "high": round(pb["high"], pr),
                            "low": round(pb["low"], pr), "close": round(pb["close"], pr), "partial": True})
            vol.append({"time": pb["date"], "value": pb["volume"], "up": pb["close"] >= float(c.iloc[-1]), "partial": True})
            live = {"date": pb["date"], "close": pb["close"], "change": pb["close"] / float(c.iloc[-1]) - 1,
                    "asof": dt.datetime.now().strftime("%m-%d %H:%M")}
        ema21 = c.ewm(span=21, adjust=False).mean()
        ok = fr["price_ok"].values.astype(bool)
        off = max(0, len(c) - 320)   # 스크리너와 같은 창(최근 320봉)으로 수축을 추적
        bs = ts.base_series(h.values[off:], lo.values[off:], cfg.piv_left, cfg.piv_right)
        pad = np.full(off, np.nan)
        bs["pivot"] = np.r_[pad, bs["pivot"]]
        bs["low_since"] = np.r_[pad, bs["low_since"]]
        for x in bs["contractions"]:
            x["start"] = x["start"] + off if x["start"] >= 0 else -1
            x["trough"] = x["trough"] + off if x["trough"] >= 0 else -1
        piv = bs["pivot"]
        cl = c.values
        with np.errstate(invalid="ignore", divide="ignore"):
            dist = cl / piv - 1
            entry = np.where((dist >= 0) & (dist <= cfg.buy_zone / 100), cl, piv)
            nat = bs["low_since"] * (1 - cfg.stop_buffer / 100)
            stop_line = np.minimum(np.maximum(nat, entry * (1 - cfg.max_stop / 100)), entry * (1 - cfg.min_stop / 100))
        b0 = bs["base_start"] + off if bs["base_start"] >= 0 else len(c)
        cur_base = np.arange(len(c)) >= b0
        piv_show = np.where(cur_base, piv, np.nan)
        stop_show = np.where(cur_base, stop_line, np.nan)
        vavg = v.rolling(50).mean().shift(1).values
        with np.errstate(invalid="ignore", divide="ignore"):
            vr = v.values / vavg
        prev_c = np.r_[np.nan, cl[:-1]]
        prev_p = np.r_[np.nan, piv[:-1]]
        with np.errstate(invalid="ignore"):
            cross = (cl > piv) & (prev_c <= prev_p)
        markers = []
        for i in np.flatnonzero(cross & ok):
            strong = bool(np.isfinite(vr[i]) and vr[i] >= 1 + cfg.breakout_vol / 100)
            if not strong and not cur_base[i]:
                continue
            markers.append({"time": times[i], "position": "belowBar", "shape": "arrowUp" if strong else "circle",
                            "text": "돌파" if strong else "", "size": 1 if strong else 0.6, "kind": "brk", "strong": strong})
        contr = bs["contractions"]
        seq_start = int(np.argmax([x["depth"] for x in contr])) if contr else 0
        for n, x in enumerate(contr[seq_start:], 1):
            if x["start"] >= 0:
                markers.append({"time": times[x["start"]], "position": "aboveBar", "shape": "arrowDown",
                                "text": f"T{n}", "size": 0.6, "kind": "vcp"})
            if x["trough"] >= 0:
                markers.append({"time": times[x["trough"]], "position": "belowBar", "shape": "arrowUp",
                                "text": f"-{x['depth'] * 100:.0f}%", "size": 0.6, "kind": "vcp"})
        markers.sort(key=lambda m: m["time"])
        rs_line = rs_ma = rs_marks = []
        if bench is not None:
            b = bench.reindex(c.index).ffill()
            rl = c / b
            first = rl.dropna()
            rl = rl / first.iloc[0] * 100 if len(first) else rl   # 첫 봉 = 100으로 맞춘 RS선
            rhi = rl.rolling(yb, min_periods=120).max()
            rs_line = series_points(times, rl.values, 2)
            rs_ma = series_points(times, rl.rolling(50).mean().values, 2)
            nh = (rl >= rhi * 0.999) & rhi.notna()
            nh_new = nh & ~nh.shift(1, fill_value=False)
            rs_marks, last_i = [], -99
            for i in np.flatnonzero(nh_new.values):
                if i - last_i >= 10:
                    rs_marks.append({"time": times[i]})
                    last_i = i
        band = [{"time": t, "ok": bool(k)} for t, k in zip(times, ok)]

        def pct(x):
            return None if x is None or not np.isfinite(x) else round(float(x) * 100, 1)
        checks = [
            {"k": "주가 > 150·200일선", "ok": r["c1"]},
            {"k": "150일선 > 200일선", "ok": r["c2"]},
            {"k": "200일선 1개월 상승", "ok": r["c3"]},
            {"k": "50일선 > 150·200일선", "ok": r["c4"]},
            {"k": "주가 > 50일선", "ok": r["c5"]},
            {"k": "52주 저점 대비 +30% 이상", "ok": r["c6"], "v": pct(r["close"] / r["lo52"] - 1) if r["lo52"] else None},
            {"k": "52주 고점 대비 -25% 이내", "ok": r["c7"], "v": pct(r["close"] / r["hi52"] - 1) if r["hi52"] else None},
            {"k": "상대강도 RS 70 이상", "ok": bool(r.get("rs_ok")), "rs": rs, "src": rs_src},
        ]
        holding = None
        for p in self.positions:
            if p.get("market") == market and str(p.get("symbol")) == str(meta.get("sym")):
                try:
                    holding = {**p, **ts.holding_signals(c, h, v, float(p["avg"]), float(p.get("stop") or 0), p.get("date"), cfg)}
                except Exception as e:  # noqa: BLE001
                    holding = {**p, "error": friendly(e)}
                break
        state_list = [{"key": k, "label": x.get("label", k), "state": x.get("state"), "dd": x.get("dd"),
                       "ftd": x.get("ftd"), "mult": ts.state_rules(x.get("state", ""))[0]} for k, x in states.items()]
        return {
            "meta": {k: meta.get(k) for k in ("sym", "name", "mkt", "yf", "tv")},
            "market": market, "currency": "USD" if market in USD_MARKETS else "KRW", "precision": dig,
            "last": {"date": times[-1], "close": float(cl[-1]),
                     "change": float(cl[-1] / cl[-2] - 1) if len(cl) > 1 else None},
            "live": live,
            "series": {"candles": candles, "volume": vol,
                       "sma50": series_points(times, fr["sma50"].values, pr), "sma150": series_points(times, fr["sma150"].values, pr),
                       "sma200": series_points(times, fr["sma200"].values, pr), "ema21": series_points(times, ema21.values, pr),
                       "pivot": series_points(times, piv_show, pr), "pivot_ok": [bool(k) for k in ok],
                       "stop": series_points(times, stop_show, pr), "band": band, "rs": rs_line, "rs_ma": rs_ma},
            "markers": markers, "rs_markers": rs_marks,
            "checks": checks, "tt_count": r["tt_count"], "price_ok": r["price_ok"],
            "rs": {"rating": rs, "src": rs_src, "score": r.get("rs_score"), "line_hi": r.get("rs_line_hi"),
                   "line_near": r.get("rs_line_near")},
            "plan": plan, "contractions": [round(x["depth"] * 100, 1) for x in contr[seq_start:]],
            "state": {"state": st, "label": st_label, "list": state_list,
                      "exposure_cap": ts.exposure_cap_for(market, states, cfg) if states else None},
            "equity": equity, "fx": fx, "holding": holding,
            "settings": {k: s[k] for k in ("account", "risk", "phase", "max_stop", "min_stop", "pyramid", "market_state")},
        }

    def fund(self, market: str, q: str, yahoo: bool = True, wait: float = 25.0) -> dict:
        meta = self.resolve(market, q)
        key = (market, meta["yf"])
        today = dt.date.today()
        hit = self.fund_cache.get(key)
        if hit and hit[0] == today and (hit[2] or time.time() - hit[3] < 900) and (len(hit) < 5 or hit[4] or not yahoo):
            f = hit[1]
        else:
            box: dict = {}

            def run():
                try:
                    box["f"] = ts.fetch_fund_combined(meta["yf"], market, CACHE, use_yahoo=yahoo)
                except Exception as e:  # noqa: BLE001
                    ts.detail("실적 조회 실패 %s: %r", meta["yf"], e)
            th = threading.Thread(target=run, daemon=True, name="fund-api")
            th.start()
            th.join(wait)
            f = box.get("f") or {}
            self.fund_cache[key] = (today, f, ts._fund_ok(f), time.time(), yahoo)
        return ts.fund_view(f, cfg_for(market, self.settings))

    # ── 스캔 ──
    def start_scan(self, market: str) -> dict:
        if market not in SCAN_KEYS:
            return {"ok": False, "error": "시장 값이 잘못됐습니다"}
        if not self.scan_busy.acquire(blocking=False):
            other = MARKET_NAME.get(self.scanning or "", "다른")
            return {"ok": False, "error": f"{other} 스캔이 진행 중입니다. 끝난 뒤 다시 누르세요."}
        S = self.scan[market]
        S.update(running=True, log=[], error=None, started=time.time(), finished=None,
                 progress={"step": 0, "steps": 5, "label": "준비"})
        self.scanning = market
        try:
            target = self._re_job if market == "re" else self._scan_job
            threading.Thread(target=target, args=(market,), daemon=True, name=f"scan-{market}").start()
        except Exception as e:  # noqa: BLE001
            S["running"] = False
            self.scanning = None
            self.scan_busy.release()
            return {"ok": False, "error": friendly(e)}
        return {"ok": True}

    def _scan_job(self, market: str):
        S = self.scan[market]
        mine = ("scan-", "fund")

        def hook(msg):
            if not threading.current_thread().name.startswith(mine):
                return
            for line in str(msg).splitlines():
                if line.strip():
                    S["log"].append(line.rstrip())
            if len(S["log"]) > 3000:
                del S["log"][:1000]

        def phook(kw):
            if not threading.current_thread().name.startswith(mine):
                return
            pr = dict(S.get("progress") or {})
            pr.update({k: v for k, v in kw.items() if k in ("done", "total", "note", "sub")})
            pr["t"] = time.time()
            S["progress"] = pr

        def stage(i: int, label: str):
            S["progress"] = {"step": i, "steps": 5, "label": label, "done": None, "total": None, "note": "", "t": time.time()}
            ts.log(f"{i}) {label}")

        ts._LOG_HOOKS.append(hook)
        ts._PROGRESS_HOOKS.append(phook)
        t0 = time.time()
        try:
            cfg = cfg_for(market, self.settings)
            ts.log(f"[{MARKET_NAME[market]} 스캔 시작] {dt.datetime.now():%Y-%m-%d %H:%M}")
            stage(1, "종목 목록")
            uni = self.universe(market)
            ts.log(f"  · {len(uni):,}개 종목")
            stage(2, "가격 데이터")
            panel = ts.load_prices(uni, cfg, CACHE)
            stage(3, "지수·환율")
            with self.lock:
                self.idx.pop(market, None)
            idx, _ = self.index_bundle(market)
            fx = self.fx_rate() if market in USD_MARKETS else 1.0
            stage(4, "분석")
            result = ts.run_screen(uni, panel, idx, fx, cfg)
            stage(5, "저장")
            for f in (ts.write_outputs(result, cfg, OUT) or {}).values():
                SYNC.mark(f)
            with self.lock:
                S.update(result=result, table=result["table"], panel=panel, date=str(result["breadth"]["date"]),
                         report=ts.market_report(result, cfg), source="방금 스캔", finished=time.time())
                for k in [k for k in self.ohlcv_cache if k[0] == market]:
                    del self.ohlcv_cache[k]
                today = dt.date.today()
                for sym, f in (result.get("funds") or {}).items():
                    self.fund_cache[(market, sym)] = (today, f, ts._fund_ok(f), time.time())
            ts.log(f"완료: 후보 {len(result['table'])}개 · {time.time() - t0:.0f}초 (결과는 브라우저 화면에서 보세요)")
        except Exception as e:  # noqa: BLE001
            ts._FLOG.exception("스캔 실패(%s)", market)
            S["error"] = friendly(e)
            S["log"].append("오류: " + S["error"])
            ts.console(f"  ! 스캔 실패: {S['error']}  (자세한 기록: {ts._RT.get('log_path')})")
        finally:
            for lst, h in ((ts._LOG_HOOKS, hook), (ts._PROGRESS_HOOKS, phook)):
                if h in lst:
                    lst.remove(h)
            S["running"] = False
            S["finished"] = S.get("finished") or time.time()
            self.scanning = None
            self.scan_busy.release()

    def _re_job(self, market: str = "re"):
        """부동산: 국토부 실거래를 받고(하루 한도 안에서) 지수·지표를 계산합니다."""
        import realestate as rex
        S = self.scan["re"]

        def logf(msg):
            ts.console(msg)
            for line in str(msg).splitlines():
                if line.strip():
                    S["log"].append(line.rstrip())

        def prog(kw):
            pr = dict(S.get("progress") or {})
            pr.update({k: v for k, v in kw.items() if k in ("done", "total", "note")})
            pr["t"] = time.time()
            S["progress"] = pr
        t0 = time.time()
        try:
            load_keys()
            logf(f"[부동산 스캔 시작] {dt.datetime.now():%Y-%m-%d %H:%M}")
            S["progress"] = {"step": 1, "steps": 2, "label": "실거래 받기", "t": time.time()}
            if rex.api_key():
                rex.update(CACHE / "re", logf, prog)
            elif not rex.has_data(CACHE / "re"):
                raise RuntimeError("국토부 인증키가 없습니다. 설정 → '공공데이터포털 인증키'에 넣으세요.")
            S["progress"] = {"step": 2, "steps": 2, "label": "지수 계산", "t": time.time()}
            res = rex.build(CACHE / "re", RE_DIR, logf)
            with self.lock:
                S.update(result=res, date=res["date"], source="방금 스캔", finished=time.time())
            logf(f"완료: 지역 {len(res['rows'])}곳 · {time.time() - t0:.0f}초")
        except Exception as e:  # noqa: BLE001
            ts._FLOG.exception("부동산 스캔 실패")
            S["error"] = friendly(e)
            S["log"].append("오류: " + S["error"])
            ts.console(f"  ! 부동산 스캔 실패: {S['error']}")
        finally:
            S["running"] = False
            S["finished"] = S.get("finished") or time.time()
            self.scanning = None
            self.scan_busy.release()

    def re_results(self) -> dict:
        fn = RE_DIR / "results.json"
        if not fn.exists():
            return {"rows": [], "aggs": [], "date": None, "source": "", "empty": True,
                    "need_key": not bool(os.environ.get("MOLIT_API_KEY"))}
        r = json.loads(fn.read_text(encoding="utf-8"))
        r["source"] = self.scan["re"].get("source") or "저장된 결과"
        r["need_key"] = not bool(os.environ.get("MOLIT_API_KEY"))
        return r

    def re_chart(self, code: str) -> dict:
        code = re.sub(r"[^0-9A-Za-z_가-힣]", "", code or "")
        fn = RE_DIR / "c" / f"{code}.json"
        if not code or not fn.exists():
            raise ValueError("이 지역 자료가 없습니다")
        return json.loads(fn.read_text(encoding="utf-8"))

    def scan_status(self, market: str, since: int = 0) -> dict:
        S = self.scan[market]
        n = len(S["log"])
        since = since if 0 <= since <= n else 0
        return {"market": market, "running": S["running"], "log": S["log"][since:], "n": n, "error": S["error"],
                "finished": S.get("finished"), "started": S.get("started"), "date": S["date"],
                "progress": S.get("progress") or {}, "now": time.time()}

    def results(self, market: str) -> dict:
        S = self.scan[market]
        t = S.get("table")
        rows = [] if t is None or t.empty else t.to_dict("records")
        res = S.get("result")
        states = res["states"] if res else None
        if states is None and self.idx.get(market):
            states = self.idx[market][2]
        return {"rows": rows, "date": S["date"], "source": S["source"], "report": S["report"],
                "breadth": res["breadth"] if res else None,
                "exposure_cap": res["exposure_cap"] if res else None,
                "states": [{"label": v.get("label"), "state": v.get("state"), "dd": v.get("dd"), "ftd": v.get("ftd")}
                           for v in states.values()] if states else []}

    # ── 설정·보유 ──
    def save_settings(self, body: dict) -> dict:
        s = dict(self.settings)
        for k, v in (body or {}).items():
            if k not in DEFAULTS:
                continue
            if k in NUM_KEYS:
                try:
                    x = float(v)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(x):
                    continue
                lo, hi = LIMITS.get(k, (-1e18, 1e18))
                s[k] = float(min(max(x, lo), hi))
            elif isinstance(DEFAULTS[k], bool):
                s[k] = bool(v)
            else:
                s[k] = str(v)
        if s["min_stop"] > s["max_stop"]:
            s["min_stop"] = s["max_stop"]
        if s["phase"] not in ts.PHASE_MULT:
            s["phase"] = "보통"
        if s["market_state"] != "자동" and s["market_state"] not in ts.MARKET_RULES:
            s["market_state"] = "자동"
        if s["source"] not in ("auto", "yahoo", "public"):
            s["source"] = "auto"
        self.settings = s
        save_json(SETTINGS_FILE, s)
        with self.lock:
            self.idx.clear()
        return {"ok": True, "settings": s}

    def positions_action(self, body: dict) -> dict:
        act = body.get("action")

        def num(x, name, allow_zero=True):
            try:
                v = float(x)
            except (TypeError, ValueError):
                raise ValueError(f"{name} 값을 숫자로 넣어 주세요") from None
            if not math.isfinite(v) or v < 0 or (v == 0 and not allow_zero):
                raise ValueError(f"{name} 값이 올바르지 않습니다")
            return v

        def day(x):
            if not x:
                return None
            try:
                return dt.date.fromisoformat(str(x)[:10]).isoformat()
            except ValueError:
                raise ValueError("매수일 형식이 올바르지 않습니다(예: 2026-11-27)") from None
        with self.lock:
            if act == "add":
                market = body.get("market", "us") if body.get("market") in MARKETS else "us"
                meta = self.resolve(market, body.get("symbol", ""))
                p = {"id": uuid.uuid4().hex[:8], "market": market, "symbol": meta["sym"], "name": meta.get("name", meta["sym"]),
                     "yf": meta["yf"], "mkt": meta.get("mkt", ""), "tv": meta.get("tv", ""),
                     "avg": num(body.get("avg"), "평균 매수가", False), "shares": num(body.get("shares") or 0, "수량"),
                     "date": day(body.get("date")), "stop": num(body.get("stop") or 0, "손절가") or None}
                self.positions = [x for x in self.positions if not (x["market"] == market and x["symbol"] == p["symbol"])]
                self.positions.append(p)
            elif act == "delete":
                self.positions = [x for x in self.positions if x.get("id") != body.get("id")]
            elif act == "update":
                for x in self.positions:
                    if x.get("id") == body.get("id"):
                        for k, nm in (("avg", "평균 매수가"), ("shares", "수량"), ("stop", "손절가")):
                            if k in body and body[k] not in (None, ""):
                                x[k] = num(body[k], nm, k != "avg")
                        if "date" in body:
                            x["date"] = day(body["date"])
            else:
                raise ValueError("알 수 없는 요청입니다")
            save_json(POS_FILE, self.positions)
        return {"ok": True}

    def positions_view(self) -> dict:
        s = self.settings
        out, tot_w, tot_r = [], 0.0, 0.0
        for p in list(self.positions):
            item = dict(p)
            try:
                meta = {"sym": p["symbol"], "name": p.get("name"), "mkt": p.get("mkt", ""), "yf": p["yf"], "tv": p.get("tv", "")}
                df = self.ohlcv(p["market"], meta)
                cfg = cfg_for(p["market"], s)
                c = df["Close"].astype(float)
                sig = ts.holding_signals(c, df["High"].astype(float).fillna(c), df["Volume"].astype(float).fillna(0),
                                         float(p["avg"]), float(p.get("stop") or 0), p.get("date"), cfg)
                fx = self.fx_rate() if p["market"] in USD_MARKETS else 1.0
                value = float(p.get("shares") or 0) * sig["last"] * fx
                risk = float(p.get("shares") or 0) * max(0.0, float(p["avg"]) - sig["stop"]) * fx
                acct = s["account"] or 1
                item.update(sig, value_krw=value, weight=value / acct * 100, risk_pct=risk / acct * 100)
                tot_w += item["weight"]
                tot_r += item["risk_pct"]
            except Exception as e:  # noqa: BLE001
                item["error"] = friendly(e)
            out.append(item)
        return {"positions": out, "total_weight": tot_w, "total_risk": tot_r,
                "max_positions": s["max_positions"], "max_heat": s["max_heat"], "account": s["account"]}

    def connect_info(self, local: bool) -> dict:
        if CLOUD:
            host = os.environ.get("SPACE_HOST", "")
            return {"cloud": True, "url": f"https://{host}/" if host else "", "lan": [], "key": None,
                    "synced": bool(SYNC.api), "port": self.port}
        lan = lan_addresses() if self.host not in ("127.0.0.1", "localhost") else []
        port = self.port
        items = []
        for x in lan:
            base = f"http://{x['ip']}:{port}/"
            items.append({"kind": x["kind"], "url": base, "full": base + (f"?key={self.key}" if local else "")})
        return {"lan": items, "key": self.key if local else None, "port": port, "local_only": not lan and self.host == "127.0.0.1",
                "local_url": f"http://127.0.0.1:{port}/"}

    def state(self, local: bool) -> dict:
        return {"version": VERSION, "settings": self.settings, "scanning": self.scanning, "local": local, "cloud": CLOUD,
                "markets": {m: {"running": self.scan[m]["running"], "date": self.scan[m]["date"],
                                "count": 0 if self.scan[m]["table"] is None else len(self.scan[m]["table"]),
                                "source": self.scan[m]["source"]} for m in MARKETS},
                "positions": len(self.positions), "keys": keys_status() if local else None,
                "re": {"running": self.scan["re"]["running"], "date": self.scan["re"]["date"]},
                "options": {"phase": list(ts.PHASE_MULT), "market_state": ["자동"] + list(ts.MARKET_RULES)}}

    def warm_up(self) -> None:
        """시작 직후 미리 받아 둡니다: 종목 목록, 지수, 한국 시세 파일, 환율. 첫 차트가 빨리 뜨게 합니다."""
        time.sleep(0.8)
        t0 = time.time()
        for m in ("kr", "us"):
            try:
                self.universe(m)
            except Exception as e:  # noqa: BLE001
                ts.console(f"  · {'한국' if m == 'kr' else '미국'} 종목 목록을 아직 받지 못했습니다({ts._short_err(e)}). 나중에 다시 시도합니다.")
        try:
            ts._krx_full(CACHE)
        except Exception as e:  # noqa: BLE001
            ts.detail("한국 시세 미리 받기 실패: %r", e)
        for m in ("kr", "us"):
            try:
                self.index_bundle(m)
            except Exception as e:  # noqa: BLE001
                ts.detail("지수 미리 받기 실패(%s): %r", m, e)
        try:
            self.fx_rate()
        except Exception as e:  # noqa: BLE001
            ts.detail("환율 미리 받기 실패: %r", e)
        ts.console(f"  · 준비 완료({time.time() - t0:.0f}초). 브라우저 화면을 쓰세요.")


def auto_scan_loop() -> None:
    """클라우드 모드: 장 마감 뒤 자동 스캔. 한국 평일 16:40, 미국 화~토 07:10(한국 시간).
    서버가 쉬다가 그 뒤에 깨어나면, 그날 결과가 없을 때 바로 한 번 돌립니다."""
    done: set = set()
    time.sleep(90)
    while True:
        try:
            now = dt.datetime.now(KST)
            hm = (now.hour, now.minute)
            plan = []
            if now.weekday() < 5 and hm >= (16, 40):
                plan.append(("kr", now.date()))
            if 1 <= now.weekday() <= 5 and hm >= (7, 10):
                plan.append(("us", now.date() - dt.timedelta(days=1)))
            for m, want in plan:
                key = (m, now.date())
                have = APP.scan[m].get("date")
                if key in done or (have and have >= want.isoformat()) or APP.scanning:
                    continue
                if APP.start_scan(m).get("ok"):
                    done.add(key)
                    ts.console(f"  · 자동 스캔 시작: {'미국' if m == 'us' else '한국'}")
        except Exception as e:  # noqa: BLE001
            ts.detail("자동 스캔 오류: %r", e)
        time.sleep(60)


APP: App | None = None


# ─────────────────────────────── HTTP ───────────────────────────────
CTYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
          ".css": "text/css; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
          ".svg": "image/svg+xml", ".woff2": "font/woff2", ".png": "image/png", ".ico": "image/x-icon",
          ".json": "application/json; charset=utf-8", ".webmanifest": "application/manifest+json; charset=utf-8"}
COMPRESSIBLE = ("text/", "application/javascript", "application/json", "application/manifest+json", "image/svg+xml")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = os.name != "nt"     # 윈도우에서는 같은 포트를 두 프로그램이 나눠 갖지 않게

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def handle_error(self, request, client_address):   # 브라우저가 먼저 끊은 연결 등은 조용히
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout, OSError)):
            return
        ts._FLOG.exception("요청 처리 오류 %s", client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "TrendTerminal/" + VERSION
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, fmt, *args):  # 접속 기록은 남기지 않음
        return

    # ── 접근 확인 ──
    def _is_local(self) -> bool:
        ip = self.client_address[0] if self.client_address else ""
        try:
            loop = ipaddress.ip_address(ip.split("%")[0]).is_loopback
        except ValueError:
            loop = False
        host = (self.headers.get("Host") or "").strip().lower()
        host = re.sub(r":\d+$", "", host).strip("[]")
        fwd = any(self.headers.get(h) for h in ("X-Forwarded-For", "Forwarded", "CF-Connecting-IP", "X-Real-IP",
                                                 "Tailscale-User-Login", "X-Forwarded-Host"))
        return loop and host in ("127.0.0.1", "localhost", "::1", "") and not fwd

    def _given_key(self, q: dict) -> str:
        k = self.headers.get("X-TT-Key") or q.get("key") or ""
        if not k:
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, val = part.strip().partition("=")
                if name == "tt_key":
                    k = val
        return k.strip().upper()

    def _authorized(self, q: dict) -> bool:
        if self._is_local():
            return True
        ip = self.client_address[0]
        rec = APP.fails.get(ip)
        now = time.time()
        if rec and rec[0] >= 30 and now - rec[1] < 600:
            return False
        k = self._given_key(q)
        if k and secrets.compare_digest(k, APP.key):
            APP.fails.pop(ip, None)
            return True
        if k:
            n = (rec[0] + 1) if rec and now - rec[1] < 600 else 1
            APP.fails[ip] = (n, now)
        return False

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return True
        try:
            o = urlparse(origin)
        except ValueError:
            return False
        return (o.netloc or "").lower() == (self.headers.get("Host") or "").lower()

    # ── 보내기 ──
    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store", extra: dict | None = None):
        try:
            if (len(body) > 1024 and ctype.startswith(COMPRESSIBLE)
                    and "gzip" in (self.headers.get("Accept-Encoding") or "")):
                body = gzip.compress(body, 5)
                extra = {**(extra or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (ConnectionError, TimeoutError, socket.timeout, OSError):
            self.close_connection = True   # 브라우저가 먼저 닫은 경우

    def _json(self, obj, code: int = 200):
        body = json.dumps(clean(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _file(self, path: Path, cache: str = "no-cache", ctype: str | None = None):
        try:
            path = path.resolve()
            root = STATIC.resolve()
            if root not in path.parents and path != root:
                return self._json({"error": "forbidden"}, 403)
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            return self._json({"error": "not found"}, 404)
        self._send(200, data, ctype or CTYPES.get(path.suffix.lower(), "application/octet-stream"), cache)

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 1_000_000:
            raise ValueError("요청이 너무 큽니다")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}

    # ── 요청 ──
    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        mk = q.get("market") if q.get("market") in MARKETS else "us"
        if u.path == "/api/scan" and q.get("market") == "re":
            mk = "re"
        path = u.path
        try:
            if path in ("/", "/index.html"):
                return self._file(STATIC / "index.html", "no-cache")
            if path == "/sw.js":
                return self._file(STATIC / "sw.js", "no-cache", "application/javascript; charset=utf-8")
            if path in ("/manifest.webmanifest", "/manifest.json"):
                return self._file(STATIC / "manifest.webmanifest", "no-cache")
            if path in ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                return self._file(STATIC / "icons" / ("apple-touch-icon.png" if "apple" in path else "favicon.png"),
                                  "public, max-age=604800")
            if path.startswith("/static/"):
                return self._file(STATIC / path[len("/static/"):], "public, max-age=86400")
            if path == "/api/ping":
                return self._json({"app": "trend-terminal", "version": VERSION, "auth": self._authorized(q)})
            if not path.startswith("/api/"):
                return self._json({"error": "not found"}, 404)
            if not self._authorized(q):
                return self._json({"error": "접속 키가 필요합니다", "need_key": True}, 401)
            local = self._is_local()
            if path == "/api/state":
                return self._json(APP.state(local))
            if path == "/api/connect":
                return self._json(APP.connect_info(local))
            if path == "/api/activity":
                a = APP.activity
                return self._json({"msg": a["msg"] if time.time() - a["t"] < 12 else "", "scanning": APP.scanning})
            if path == "/api/scan":
                return self._json(APP.scan_status(mk, int(q.get("since", 0) or 0)))
            if path == "/api/results":
                return self._json(APP.results(mk))
            if path == "/api/re/results":
                return self._json(APP.re_results())
            if path == "/api/re/chart":
                return self._json(APP.re_chart(q.get("code", "")))
            if path == "/api/search":
                return self._json(APP.search(mk, q.get("q", "")))
            if path == "/api/chart":
                return self._json(APP.build_chart(mk, q.get("symbol", "")))
            if path == "/api/fund":
                return self._json(APP.fund(mk, q.get("symbol", "")))
            if path == "/api/positions":
                return self._json(APP.positions_view())
            if path == "/api/log":
                lp = ts._RT.get("log_path")
                lines = []
                if lp and Path(lp).exists():
                    with open(lp, encoding="utf-8", errors="replace") as fh:
                        lines = fh.readlines()[-int(min(max(int(q.get("n", 300) or 300), 10), 3000)):]
                return self._send(200, "".join(lines).encode("utf-8"), "text/plain; charset=utf-8")
            return self._json({"error": "not found"}, 404)
        except (ValueError, RuntimeError) as e:
            ts.detail("요청 실패 %s: %s", path, e)
            return self._json({"error": friendly(e)}, 400)
        except Exception as e:  # noqa: BLE001
            ts._FLOG.exception("요청 처리 오류 %s", self.path)
            return self._json({"error": f"처리 중 오류가 났습니다({friendly(e)}). 자세한 내용은 기록 파일에 있습니다."}, 500)

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if not self._same_origin():
                return self._json({"error": "다른 사이트에서 온 요청은 받지 않습니다"}, 403)
            if u.path == "/api/shutdown":
                if not self._is_local():
                    return self._json({"error": "forbidden"}, 403)
                self._json({"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.3), APP.srv.shutdown()), daemon=True).start()
                return None
            if not self._authorized(q):
                return self._json({"error": "접속 키가 필요합니다", "need_key": True}, 401)
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json({"error": "JSON 요청만 받습니다"}, 415)
            body = self._read_body()
            if u.path == "/api/settings":
                return self._json(APP.save_settings(body))
            if u.path == "/api/keys":
                if not self._is_local():
                    return self._json({"error": "연결 정보는 이 PC에서만 바꿀 수 있습니다"}, 403)
                return self._json({"ok": True, "keys": save_keys(body)})
            if u.path == "/api/scan":
                return self._json(APP.start_scan(body.get("market", "us")))
            if u.path == "/api/positions":
                return self._json(APP.positions_action(body))
            return self._json({"error": "not found"}, 404)
        except (ValueError, RuntimeError, json.JSONDecodeError) as e:
            return self._json({"error": friendly(e)}, 400)
        except Exception as e:  # noqa: BLE001
            ts._FLOG.exception("요청 처리 오류 %s", self.path)
            return self._json({"error": f"처리 중 오류가 났습니다({friendly(e)})"}, 500)


# ─────────────────────────────── 시작 ───────────────────────────────
_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe(port: int):
    """그 포트에서 이 앱이 돌고 있으면 버전을 돌려줍니다(예전 버전 포함)."""
    try:
        with _NOPROXY.open(f"http://127.0.0.1:{port}/api/state", timeout=2) as r:
            j = json.loads(r.read().decode("utf-8"))
        if isinstance(j, dict) and "markets" in j and "version" in j:
            return str(j["version"])
    except Exception:  # noqa: BLE001
        pass
    return None


def ask_shutdown(port: int) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with _NOPROXY.open(req, timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def bind(host: str, port: int):
    try:
        return Server((host, port), Handler)
    except OSError:
        return None


def main(argv=None):
    global APP
    ap = argparse.ArgumentParser(description="추세추종 터미널 (스크리너 + 차트 지표 + 비중 계산)")
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--host", default=None, help="기본값 0.0.0.0(휴대폰 접속 허용, 접속 키 필요)")
    ap.add_argument("--local-only", action="store_true", help="이 컴퓨터에서만 접속")
    ap.add_argument("--no-browser", action="store_true", help="브라우저 자동 열기 끄기")
    ap.add_argument("--no-warmup", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    for d in (DATA, OUT, CACHE, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    load_keys()
    ts._RT["yf_cache"] = str(CACHE / "yfinance")
    ts._RT["quiet_tables"] = True          # 스캔 결과 표는 브라우저 화면에만(검은 창은 진행 상황만)
    log_path = ts.setup_runtime(LOGS)
    if not (STATIC / "index.html").exists():
        ts.console(f"static 폴더를 찾지 못했습니다: {STATIC}\ntrend_app.py와 같은 폴더에 static 폴더를 두세요.")
        ts.flush_console()
        sys.exit(2)
    host = "127.0.0.1" if a.local_only else (a.host or "0.0.0.0")
    ts.console(f"추세추종 터미널 v{VERSION}")

    srv, port = bind(host, a.port), a.port
    if srv is None:
        ver = probe(a.port)
        if ver == VERSION:
            url = f"http://127.0.0.1:{a.port}/"
            ts.console(f"  · 이미 실행 중입니다. 브라우저에서 엽니다: {url}\n  (이 창은 닫아도 됩니다)")
            if not a.no_browser:
                webbrowser.open(url)
            ts.flush_console()
            time.sleep(3)
            return
        if ver is not None:
            ts.console(f"  · 이전 버전(v{ver})이 {a.port}번 포트에서 실행 중입니다. 종료를 요청합니다…")
            ask_shutdown(a.port)
            for _ in range(10):
                time.sleep(0.5)
                srv = bind(host, a.port)
                if srv:
                    break
            if srv is None:
                ts.console("  · 이전 버전 창(검은 창)을 닫아 주세요. 닫으면 이어서 시작합니다(최대 60초 기다림).")
                for _ in range(120):
                    time.sleep(0.5)
                    srv = bind(host, a.port)
                    if srv:
                        break
        if srv is None:
            for p in range(a.port + 1, a.port + 15):
                srv = bind(host, p)
                if srv:
                    port = p
                    ts.console(f"  · {a.port}번 포트를 다른 프로그램이 쓰고 있어 {p}번으로 엽니다")
                    break
    if srv is None:
        ts.console(f"{a.port}번 근처 포트를 모두 쓸 수 없습니다. --port 9000 처럼 다른 번호로 실행하세요.")
        ts.flush_console()
        sys.exit(2)

    if CLOUD:
        SYNC.start()             # 보유·설정을 먼저 내려받은 뒤 앱 상태를 만듭니다
    APP = App()
    APP.port, APP.host, APP.srv = port, host, srv
    ts._LOG_HOOKS.append(APP.note)
    url = f"http://127.0.0.1:{port}/"
    if CLOUD:
        host_name = os.environ.get("SPACE_HOST", "")
        ts.console(f"  클라우드 주소: https://{host_name}/" if host_name else "  클라우드 모드")
        ts.console("  접속 키: Space 설정의 TT_ACCESS_KEY" if os.environ.get("TT_ACCESS_KEY")
                   else f"  접속 키: {APP.key}  (Space 설정에 TT_ACCESS_KEY를 넣으면 그 값으로 바뀝니다)")
        threading.Thread(target=auto_scan_loop, daemon=True, name="autoscan").start()
    ts.console(f"  이 컴퓨터    : {url}")
    lans = lan_addresses() if host != "127.0.0.1" and not CLOUD else []
    for x in lans[:3]:
        tag = "Tailscale" if x["kind"] == "tailscale" else "같은 와이파이"
        ts.console(f"  휴대폰({tag}): http://{x['ip']}:{port}/?key={APP.key}")
    if lans:
        ts.console("               (화면 오른쪽 위 '휴대폰' 버튼을 누르면 QR 코드가 나옵니다. 윈도우 방화벽 창이 뜨면 '허용')")
    ts.console(f"  데이터 폴더  : {DATA}")
    ts.console(f"  기록 파일    : {log_path}  (문제가 생기면 이 파일을 보여 주세요)")
    ts.console("  끄려면 이 창을 닫거나 Ctrl+C")
    if not a.no_warmup:
        threading.Thread(target=APP.warm_up, daemon=True, name="warmup").start()
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        ts.console("\n종료합니다.")
    finally:
        try:
            srv.server_close()
        except OSError:
            pass
        ts.flush_console()


def run(argv=None) -> int:
    """실행 진입점(오류가 나도 창에 이유를 남기고 종료 코드를 돌려줌)."""
    try:
        main(argv)
        return 0
    except SystemExit as e:
        return int(e.code or 0) if not isinstance(e.code, str) else 1
    except KeyboardInterrupt:
        return 0
    except BaseException as e:  # noqa: BLE001
        try:
            ts._FLOG.exception("앱 시작 오류")
            ts.console(f"앱을 시작하지 못했습니다: {e}\n자세한 기록: {ts._RT.get('log_path')}")
            ts.flush_console()
        except Exception:  # noqa: BLE001
            print(f"앱을 시작하지 못했습니다: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(run())
