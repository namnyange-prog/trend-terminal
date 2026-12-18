# -*- coding: utf-8 -*-
"""자동매매 터미널(대시보드) — 서버에서 실행기 옆에 떠서 상태·손익·보유·주문·계획·기록을 한 화면에 보여 주고,
연결 설정(키 입력)·점검을 버튼으로 합니다.

보안
  · 127.0.0.1에만 엽니다. 바깥에서는 Caddy가 HTTPS(서버IP.sslip.io)로, 윈도우 PC면 Tailscale Serve가(내 기기끼리만) 받아 넘겨 줍니다.
  · 비밀번호 로그인(PBKDF2-SHA256 20만 번) + 세션 쿠키(HttpOnly·SameSite=Strict, HTTPS면 Secure).
  · 바꾸는 요청(POST)은 같은 출처 + 전용 헤더가 있어야만 받음(다른 사이트가 대신 누르기 방지).
  · 로그인을 5번 틀리면 그 주소는 15분 잠금. 키 값은 화면으로 다시 보내지 않음(설정됨/없음만).

사용(서버)
  python tools/dashboard.py serve [--port 8787]     # systemd 서비스(trend-dashboard)가 이렇게 띄움
  python tools/dashboard.py password                 # 새 비밀번호 만들기(한 번만 화면에 표시)
  python tools/dashboard.py demo [--port 8788]       # 예시 자료로 화면 보기(로그인 없음, 이 컴퓨터에서만)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
KST = dt.timezone(dt.timedelta(hours=9))
HOME = Path(os.environ.get("AUTOTRADE_HOME", str(Path.home() / "autotrade")))
DEMO = False

# 설정 화면에서 받을 수 있는 키(이 밖의 키는 받지 않음). secret=True면 값은 화면에 다시 보내지 않음
SCHEMA = [
    ("KIS_PAPER_APP_KEY", "한국투자증권 모의투자 앱 키", True),
    ("KIS_PAPER_APP_SECRET", "한국투자증권 모의투자 앱 시크릿", True),
    ("KIS_PAPER_CANO", "모의투자 계좌번호(8자리 또는 10자리)", True),
    ("KIS_REAL_APP_KEY", "한국투자증권 실전 앱 키", True),
    ("KIS_REAL_APP_SECRET", "한국투자증권 실전 앱 시크릿", True),
    ("KIS_REAL_CANO", "실전 계좌번호(8자리 또는 10자리)", True),
    ("TELEGRAM_BOT_TOKEN", "텔레그램 봇 토큰", True),
    ("TELEGRAM_CHAT_ID", "텔레그램 채팅 번호", False),
    ("DART_API_KEY", "DART 인증키(실적 조건)", True),
    ("SESSION_OVERRIDES", "늦은 개장일(예: 2027-11-18=10:00-16:30)", False),
    ("HEARTBEAT_URL", "컴퓨터가 꺼지면 알려 줄 주소(선택, 예: https://hc-ping.com/…)", True),
]
KEYS = {k for k, _, _ in SCHEMA}


def now() -> dt.datetime:
    return dt.datetime.now(KST)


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


def read_json(p: Path, default=None):
    try:
        return json.loads(read_text(p))
    except (OSError, ValueError):
        return default


def write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_file(tmp, p)


# ─────────────────────────────── .env ───────────────────────────────
ENV_LOCK = threading.Lock()


def read_env() -> dict:
    out = {}
    f = HOME / ".env"
    if f.exists():
        for line in read_text(f, "utf-8-sig").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                out[k.strip()] = v.split(" #")[0].split("\t#")[0].strip().strip('"').strip("'")
    return out


def write_env(vals: dict) -> None:
    """.env 다시 쓰기(권한 600, 원자적 교체). 바뀌면 실행기가 알아서 다시 시작해 새 설정을 읽음."""
    with ENV_LOCK:
        cur = read_env()
        cur.update(vals)
        cur = {k: v for k, v in cur.items() if v != ""}
        lines = ["# 자동매매 설정 — 대시보드가 씁니다. 이 파일은 서버에만 두고 공개 저장소에 올리지 마세요.",
                 f"# 마지막 변경 {now():%Y-%m-%d %H:%M}"]
        lines += [f"{k}={v}" for k, v in sorted(cur.items())]
        f = HOME / ".env"
        HOME.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        replace_file(tmp, f)


def env_cfg(e: dict) -> dict:
    """tools/kis.py env_config와 같은 규칙(파일 값 기준)."""
    env = e.get("KIS_ENV", "paper") or "paper"
    p = "KIS_REAL_" if env == "real" else "KIS_PAPER_"
    g = lambda k, d="": (e.get(p + k) or e.get("KIS_" + k) or d).strip()  # noqa: E731
    cano = g("CANO").replace("-", "")
    return {"env": env, "cano": cano[:8], "ready": bool(g("APP_KEY") and g("APP_SECRET") and cano)}


def ready_for(e: dict, mode: str) -> bool:
    return env_cfg(dict(e, KIS_ENV=mode))["ready"]


def active_dir() -> Path:
    st = read_json(HOME / "data" / "status.json", {}) or {}
    if st.get("folder") and (HOME / "data" / st["folder"]).exists():
        return HOME / "data" / st["folder"]
    c = env_cfg(read_env())
    return HOME / "data" / f"{c['env']}-{(c['cano'] or 'x')[-4:]}"


def account_dirs() -> list[str]:
    d = HOME / "data"
    return sorted(p.name for p in d.glob("*-*") if p.is_dir() and (p / "state.json").exists()) if d.exists() else []


# ─────────────────────────────── 계산 ───────────────────────────────
def pnl(series: list[tuple[str, float]], flows: list[dict]) -> dict:
    """입출금을 뺀 수익(시간 가중). series = [(날짜, 관리 자산)] 오름차순."""
    fl: dict[str, float] = {}
    for f in flows:
        fl[f["d"]] = fl.get(f["d"], 0.0) + float(f["amount"])
    pts, idx, peak, mdd = [], 1.0, 1.0, 0.0
    for i, (d, v) in enumerate(series):
        if i > 0 and series[i - 1][1] > 0:
            idx *= (v - fl.get(d, 0.0)) / series[i - 1][1]
        peak = max(peak, idx)
        mdd = min(mdd, idx / peak - 1)
        pts.append({"d": d, "v": round(v), "idx": round(idx, 6), "dd": round(idx / peak - 1, 6)})
    out = {"points": pts, "twr": idx - 1 if pts else 0.0, "mdd": mdd, "dd_now": pts[-1]["dd"] if pts else 0.0}
    if len(series) >= 2:
        d1, v1 = series[-1]
        v0 = series[-2][1]
        out["day"] = v1 - v0 - fl.get(d1, 0.0)
        out["day_pct"] = (v1 - fl.get(d1, 0.0)) / v0 - 1 if v0 else 0.0
        out["net"] = v1 - series[0][1] - sum(a for d, a in fl.items() if d > series[0][0])
        for key, start in (("mtd", d1[:7]), ("ytd", d1[:4])):
            base = next((p for p in reversed(pts) if p["d"] < start), pts[0])
            out[key] = pts[-1]["idx"] / base["idx"] - 1
    return out


def tail_lines(paths: list[Path], n: int) -> list[str]:
    lines: list[str] = []
    for p in paths:
        if p.exists():
            with open(p, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 400_000))
                lines += fh.read().decode("utf-8", "replace").splitlines()[-n:]
    return lines[-n:]


def month_logs(fd: Path) -> list[Path]:
    logs = sorted((fd / "logs").glob("20??-??.log"))
    return logs[-2:]


def plan_summary(fd: Path) -> dict | None:
    ps = sorted((fd / "plans").glob("20*.json"))
    if not ps:
        return None
    p = read_json(ps[-1], {}) or {}
    nm = p.get("names", {})
    w = p.get("weights", {}).get("KR", 0.7)
    fl = lambda x: int(x)  # noqa: E731
    return {"asof": p.get("asof"), "next": p.get("next"), "ddm": p.get("ddm"), "kr_idle": p.get("kr_idle"), "rebalance": p.get("rebalance"),
            "since": p.get("since"), "live_start": p.get("live_start"), "weights": p.get("weights"), "fund": p.get("fund"),
            "market": p.get("market"), "slots": p.get("slots"),
            "orders": [{"name": nm.get(o["sym"], o["sym"]), "code": o["sym"].split(".")[0], "g": o.get("g"), "limit": fl(o["limit"]),
                        "stop": fl(o["stop"]), "w": round(o["w"] * w, 2)} for o in p.get("orders", [])],
            "backups": [{"name": nm.get(o["sym"], o["sym"]), "code": o["sym"].split(".")[0], "limit": fl(o["limit"]), "stop": fl(o["stop"]),
                         "w": round(o["w"] * w, 2)} for o in p.get("backups", [])],
            "positions": [{"name": nm.get(q["sym"], q["sym"]), "code": q["sym"].split(".")[0], "exit": q.get("exit"), "ret": q.get("ret"),
                           "stop": q.get("stop"), "held": q.get("held"), "w": round((q.get("w") or 0) * w, 2)} for q in p.get("positions", [])]}


def overview() -> dict:
    fd = active_dir()
    live = read_json(fd / "live.json", {}) or {}
    state = read_json(fd / "state.json", {}) or {}
    status = read_json(HOME / "data" / "status.json", {}) or {}
    if DEMO:
        status["t"] = (now() - dt.timedelta(seconds=4)).isoformat(timespec="seconds")
    flows = read_json(fd / "flows.json", []) or []
    snap = live.get("snapshot") or {}
    eqh = state.get("eq_hist", {})
    series = sorted((d, float(v)) for d, v in eqh.items())
    today = now().date().isoformat()
    if snap.get("managed") and snap.get("t", "")[:10] == today:
        series = [x for x in series if x[0] != today] + [(today, float(snap["managed"]))]
    P = pnl(series, flows)
    intra = []
    f = fd / "intraday" / f"{today}.jsonl"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                intra.append(json.loads(line))
            except ValueError:
                pass
    age = None
    if status.get("t"):
        try:
            age = (now() - dt.datetime.fromisoformat(status["t"])).total_seconds()
        except ValueError:
            age = None
    alerts = [line[20:].replace("텔레그램: ", "", 1) for line in tail_lines(month_logs(fd), 3000) if "텔레그램: " in line][-40:]
    alert_t = [line[:19] for line in tail_lines(month_logs(fd), 3000) if "텔레그램: " in line][-40:]
    e = read_env()
    return {"now": now().isoformat(timespec="seconds"), "demo": DEMO, "win": os.name == "nt", "folder": fd.name, "folders": account_dirs(),
            "status": status, "age": age, "live": {k: v for k, v in live.items() if k != "snapshot"}, "snapshot": snap,
            "pnl": {k: v for k, v in P.items() if k != "points"}, "series": P["points"][-400:], "intraday": intra,
            "plan": plan_summary(fd), "flows": flows, "alerts": list(zip(alert_t, alerts))[::-1],
            "env": {"mode": e.get("KIS_ENV", "paper"), "paper_ready": ready_for(e, "paper"), "real_ready": ready_for(e, "real"),
                    "telegram": bool(e.get("TELEGRAM_BOT_TOKEN") and e.get("TELEGRAM_CHAT_ID")), "dart": bool(e.get("DART_API_KEY")),
                    "allow_real": e.get("ALLOW_REAL", "").lower() == "yes", "checks": checks_for(e)}}


def orders(day: str) -> dict:
    fd = active_dir()
    days = sorted(p.stem for p in (fd / "journal").glob("20*.jsonl"))
    if not day:
        day = days[-1] if days else now().date().isoformat()
    rows: dict[str, dict] = {}
    f = fd / "journal" / f"{day}.jsonl"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            k = r.get("key", "")
            x = rows.setdefault(k, {"t": r.get("t", "")[11:19], "job": r.get("job"), "code": r.get("code"), "side": r.get("side"),
                                    "qty": r.get("qty"), "price": r.get("price"), "market": r.get("market"), "why": r.get("why"), "status": "보내는 중"})
            if "ok" in r:
                x["status"] = ("확인(재연결)" if r.get("recovered") else "접수") if r["ok"] else "실패"
                x["err"] = r.get("err", "")
                x["odno"] = r.get("odno", "")
    live = read_json(fd / "live.json", {}) or {}
    names = {c: h.get("name") for c, h in ((live.get("snapshot") or {}).get("holdings") or {}).items()}
    for src in ("owned", "pending"):
        names.update({c: o.get("name") for c, o in (live.get(src) or {}).items()})
    plan = plan_summary(fd) or {}
    for k in ("orders", "backups", "positions"):
        names.update({o["code"]: o["name"] for o in plan.get(k, [])})
    out = list(rows.values())
    for x in out:
        x["name"] = names.get(x["code"]) or x["code"]
    return {"day": day, "days": days[-60:], "rows": out}


def logs(kind: str, n: int) -> dict:
    fd = active_dir()
    if kind == "plan":
        ps = sorted((fd / "logs").glob("plan_*.log"))
        lines = tail_lines(ps[-1:], n) if ps else []
    else:
        lines = tail_lines(month_logs(fd), n)
        if kind == "alert":
            lines = [x for x in lines if "텔레그램: " in x]
        elif kind == "error":
            lines = [x for x in lines if re.search(r"오류|실패|⚠|Traceback|Error", x)]
    return {"lines": lines[-n:]}


def settings() -> dict:
    e = read_env()
    items = []
    for k, label, secret in SCHEMA:
        v = e.get(k, "")
        if not v and k.startswith("KIS_PAPER_"):            # 예전 이름(KIS_APP_KEY 등)은 모의투자 키로 봄
            v = e.get("KIS_" + k[len("KIS_PAPER_"):], "")
        items.append({"key": k, "label": label, "secret": secret, "set": bool(v),
                      "value": "" if secret else v, "hint": ("····" + v[-2:]) if (secret and k.endswith("_CANO") and v) else ""})
    return {"items": items, "mode": e.get("KIS_ENV", "paper"), "paper_ready": ready_for(e, "paper"), "real_ready": ready_for(e, "real"),
            "allow_real": e.get("ALLOW_REAL", "").lower() == "yes", "live_start": e.get("LIVE_START", "")}


def clean(k: str, v: str) -> str:
    v = (v or "").strip()
    if any(ch in v for ch in "\n\r#\"'") or len(v) > 600:
        raise ValueError(f"{k}: 쓸 수 없는 글자가 있거나 너무 깁니다")
    if k.endswith("_CANO") and v:
        d = v.replace("-", "")
        if not re.fullmatch(r"\d{8}(\d{2})?", d):
            raise ValueError("계좌번호는 숫자 8자리(또는 10자리)")
        v = d
    if k == "TELEGRAM_CHAT_ID" and v and not re.fullmatch(r"-?\d{3,20}", v):
        raise ValueError("텔레그램 채팅 번호는 숫자")
    if k == "SESSION_OVERRIDES" and v and not re.fullmatch(r"(\d{4}-\d{2}-\d{2}=\d{2}:\d{2}-\d{2}:\d{2})(,\d{4}-\d{2}-\d{2}=\d{2}:\d{2}-\d{2}:\d{2})*", v):
        raise ValueError("늦은 개장일 형식: 2027-11-18=10:00-16:30 (여러 개는 쉼표)")
    if k == "HEARTBEAT_URL" and v and not re.fullmatch(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~/-]*)?", v):
        raise ValueError("살아 있음 알림 주소는 https://로 시작하는 주소")
    return v


# ─────────────────────────────── 버튼(점검·명령) ───────────────────────────────
def send_cmd(cmd: str) -> dict:
    fd = active_dir()
    (fd / "cmd").mkdir(parents=True, exist_ok=True)
    write_json(fd / "cmd" / f"{time.time():.3f}.json", {"cmd": cmd, "t": now().isoformat()})
    return {"ok": True, "msg": {"halt": "멈춤 명령을 보냈습니다(몇 초 안에 반영).", "resume": "시작 명령을 보냈습니다(몇 초 안에 반영).",
                                "plan": "계획 만들기를 시작했습니다(몇 분 걸림, 끝나면 텔레그램·계획 탭).",
                                "snapshot": "잔고를 새로 읽어 오라고 했습니다.", "reload": "실행기를 다시 시작합니다."}.get(cmd, "보냄")}


CHECKS_F = HOME / "data" / "checks.json"


def checks_for(e: dict) -> dict:
    """점검 버튼의 마지막 결과(지금 모드, 지금 키로 한 것만) → 점검 목록의 ✓ 표시."""
    sig = key_sig(e)
    return {k: v for k, v in (read_json(CHECKS_F, {}) or {}).items() if isinstance(v, dict) and v.get("sig") == sig}


def key_sig(e: dict) -> str:
    """키가 바뀌면 예전 ✓를 지우려고 쓰는 짧은 지문(키 자체는 남기지 않음)."""
    import hashlib
    raw = "|".join(str(e.get(k, "")) for k in ("KIS_ENV", "KIS_PAPER_APP_KEY", "KIS_PAPER_CANO", "KIS_REAL_APP_KEY", "KIS_REAL_CANO",
                                               "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DART_API_KEY"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def save_check(name: str, r: dict) -> dict:
    if not DEMO:
        try:
            c = read_json(CHECKS_F, {}) or {}
            c[name] = {"ok": bool(r.get("ok")), "t": now().isoformat(timespec="seconds"), "sig": key_sig(read_env())}
            CHECKS_F.parent.mkdir(parents=True, exist_ok=True)
            write_json(CHECKS_F, c)
        except OSError:
            pass
    return r


def run_check(order: bool) -> dict:
    env = dict(os.environ, AUTOTRADE_HOME=str(HOME), PYTHONUTF8="1")
    cmd = [sys.executable, str(ROOT / "tools" / "autotrade.py"), "check"] + (["--order"] if order else [])
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=240, env=env, encoding="utf-8", errors="replace")
        out = (r.stdout + ("\n" + r.stderr[-2000:] if r.returncode and r.stderr else "")).strip()
        return {"ok": r.returncode == 0, "msg": out}
    except subprocess.TimeoutExpired as e:
        part = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return {"ok": False, "msg": (part.strip() + "\n" if part.strip() else "") + "✗ 시간 초과(4분) — 위 마지막 줄 다음 단계에서 증권사 서버가 답하지 않았습니다."}


def tg_find() -> dict:
    tok = read_env().get("TELEGRAM_BOT_TOKEN", "")
    if not tok:
        return {"ok": False, "msg": "먼저 텔레그램 봇 토큰을 저장하세요."}
    try:
        r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=15).json()
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "msg": f"텔레그램 연결 실패: {type(e).__name__}"}
    if not r.get("ok"):
        return {"ok": False, "msg": f"텔레그램: {r.get('description', '토큰 확인')}"}
    chats = {}
    for u in r.get("result", []):
        c = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
        if c.get("id"):
            chats[str(c["id"])] = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("username") or ""
    if not chats:
        return {"ok": False, "msg": "봇에게 온 메시지가 없습니다. 텔레그램에서 봇에게 아무 말이나 보낸 뒤 다시 누르세요."}
    return {"ok": True, "msg": "찾은 채팅: " + ", ".join(f"{k}({v})" for k, v in chats.items()), "chats": chats}


def tg_test() -> dict:
    e = read_env()
    if not (e.get("TELEGRAM_BOT_TOKEN") and e.get("TELEGRAM_CHAT_ID")):
        return {"ok": False, "msg": "토큰과 채팅 번호를 먼저 저장하세요."}
    try:
        r = requests.post(f"https://api.telegram.org/bot{e['TELEGRAM_BOT_TOKEN']}/sendMessage",
                          data={"chat_id": e["TELEGRAM_CHAT_ID"], "text": "🔧 자동매매 터미널 시험 메시지입니다."}, timeout=15).json()
    except (requests.RequestException, ValueError) as ex:
        return {"ok": False, "msg": f"텔레그램 연결 실패: {type(ex).__name__}"}
    return {"ok": bool(r.get("ok")), "msg": "보냈습니다. 텔레그램을 확인하세요." if r.get("ok") else f"실패: {r.get('description')}"}


def dart_test() -> dict:
    k = read_env().get("DART_API_KEY", "")
    if not k:
        return {"ok": False, "msg": "DART 인증키를 먼저 저장하세요."}
    try:
        r = requests.get("https://opendart.fss.or.kr/api/list.json", params={"crtfc_key": k, "page_count": 1}, timeout=15).json()
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "msg": f"DART 연결 실패: {type(e).__name__}"}
    st = str(r.get("status"))
    return {"ok": st in ("000", "013"), "msg": "DART 인증키 정상" if st in ("000", "013") else f"DART: {r.get('message', st)}"}


# ─────────────────────────────── 로그인 ───────────────────────────────
AUTH_F = HOME / "dashboard.json"
SESS: dict[str, float] = {}
FAILS: dict[str, list] = {}
LOCK = threading.Lock()


def set_password(pw: str) -> None:
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    write_json(AUTH_F, {"salt": salt.hex(), "hash": h.hex(), "iter": 200_000, "t": now().isoformat()})
    os.chmod(AUTH_F, 0o600)
    with LOCK:
        SESS.clear()


def check_password(pw: str) -> bool:
    a = read_json(AUTH_F)
    if not a:
        return False
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(a["salt"]), int(a["iter"]))
    return hmac.compare_digest(h.hex(), a["hash"])


def new_password() -> str:
    alpha = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    pw = "-".join("".join(secrets.choice(alpha) for _ in range(5)) for _ in range(4))
    set_password(pw)
    return pw


# ─────────────────────────────── HTTP ───────────────────────────────
class H(BaseHTTPRequestHandler):
    server_version = "tt"
    sys_version = ""

    def log_message(self, fmt, *args):      # 접속 기록은 남기지 않음(비밀번호·토큰이 주소에 실리지 않지만 조용히)
        pass

    def ip(self) -> str:
        xf = self.headers.get("X-Forwarded-For", "")
        if self.client_address[0] in ("127.0.0.1", "::1") and xf:
            return xf.split(",")[-1].strip()
        return self.client_address[0]

    def https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "") == "https"

    def token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tt":
                return v
        return ""

    def authed(self) -> bool:
        if DEMO:
            return True
        t = self.token()
        with LOCK:
            exp = SESS.get(t)
            if exp and exp > time.time():
                return True
            SESS.pop(t, None)
        return False

    def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None, nonce: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self' data:; font-src 'self'; "
                         "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def js(self, obj, code: int = 200, extra: dict | None = None) -> None:
        self.send(code, json.dumps(obj, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8", extra)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("너무 큼")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    # ───── GET ─────
    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            html = (ROOT / "tools" / "dashboard.html").read_text(encoding="utf-8").replace("__NONCE__", nonce)
            return self.send(200, html.encode(), "text/html; charset=utf-8", nonce=nonce)
        m = re.fullmatch(r"/static/fonts/([A-Za-z0-9_-]+\.woff2)", u.path)
        if m:
            f = ROOT / "static" / "fonts" / m.group(1)
            if f.exists():
                return self.send(200, f.read_bytes(), "font/woff2", {"Cache-Control": "max-age=604800"})
            return self.send(404, b"", "text/plain")
        if u.path == "/api/me":
            return self.js({"ok": self.authed(), "demo": DEMO, "has_password": DEMO or AUTH_F.exists()})
        if not self.authed():
            return self.js({"ok": False, "msg": "로그인 필요"}, 401)
        try:
            if u.path == "/api/overview":
                return self.js(overview())
            if u.path == "/api/orders":
                return self.js(orders(q.get("day", "")))
            if u.path == "/api/logs":
                return self.js(logs(q.get("kind", "all"), min(int(q.get("n", 300)), 2000)))
            if u.path == "/api/settings":
                return self.js(settings())
        except Exception as e:  # noqa: BLE001
            return self.js({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)
        return self.js({"ok": False, "msg": "없는 주소"}, 404)

    # ───── POST ─────
    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        org = self.headers.get("Origin", "")
        if self.headers.get("X-TT") != "1" or (org and urlparse(org).netloc != self.headers.get("Host", "")):
            return self.js({"ok": False, "msg": "허용되지 않은 요청"}, 403)
        try:
            b = self.body()
        except ValueError:
            return self.js({"ok": False, "msg": "요청 형식 오류"}, 400)
        if u.path == "/api/login":
            ip = self.ip()
            with LOCK:
                n, until = FAILS.get(ip, [0, 0.0])
                if until > time.time():
                    return self.js({"ok": False, "msg": f"잠금 중 — {int((until - time.time()) / 60) + 1}분 뒤 다시"}, 429)
            if DEMO or check_password(str(b.get("password", ""))):
                t = secrets.token_urlsafe(32)
                with LOCK:
                    SESS[t] = time.time() + 12 * 3600
                    FAILS.pop(ip, None)
                ck = f"tt={t}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200" + ("; Secure" if self.https() else "")
                return self.js({"ok": True}, 200, {"Set-Cookie": ck})
            time.sleep(1.0)
            with LOCK:
                n += 1
                FAILS[ip] = [0, time.time() + 900] if n >= 5 else [n, 0.0]
            return self.js({"ok": False, "msg": "비밀번호가 틀렸습니다" + (" — 15분 잠금" if n >= 5 else f" ({n}/5)")}, 401)
        if u.path == "/api/logout":
            with LOCK:
                SESS.pop(self.token(), None)
            return self.js({"ok": True}, 200, {"Set-Cookie": "tt=; Path=/; Max-Age=0"})
        if not self.authed():
            return self.js({"ok": False, "msg": "로그인 필요"}, 401)
        try:
            return self.js(self.post_api(u.path, b))
        except ValueError as e:
            return self.js({"ok": False, "msg": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            return self.js({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)

    def post_api(self, path: str, b: dict) -> dict:
        if path == "/api/settings":
            vals = {}
            for k, v in (b.get("values") or {}).items():
                if k not in KEYS:
                    raise ValueError(f"받지 않는 항목: {k}")
                if v is None:
                    continue
                vals[k] = clean(k, str(v))
                if k.endswith("_CANO") and len(vals[k]) == 10:
                    vals[k[:-4] + "PRDT"], vals[k] = vals[k][8:], vals[k][:8]
            if not vals:
                raise ValueError("바꿀 값이 없습니다")
            if DEMO:
                return {"ok": True, "msg": "예시 화면이라 저장하지 않았습니다."}
            write_env(vals)
            return {"ok": True, "msg": f"{len(vals)}개 저장 — 실행기가 몇 초 안에 새 설정으로 다시 시작합니다."}
        if path == "/api/mode":
            mode = b.get("mode")
            e = read_env()
            if mode == "real":
                if b.get("confirm") != "실전 전환":
                    raise ValueError("확인 문구 '실전 전환'을 정확히 적어 주세요")
                if not ready_for(e, "real"):
                    raise ValueError("실전 앱 키·시크릿·계좌번호를 먼저 저장하세요")
                if not DEMO:
                    write_env({"KIS_ENV": "real", "ALLOW_REAL": "yes"})
                return {"ok": True, "msg": "실전으로 바꿨습니다. 실전 계좌는 새 기록 폴더·멈춤 상태로 시작합니다 — 점검 뒤 [자동매매 시작]."}
            if mode == "paper":
                if not DEMO:
                    write_env({"KIS_ENV": "paper"})
                return {"ok": True, "msg": "모의투자로 바꿨습니다."}
            raise ValueError("모드는 paper 또는 real")
        if path == "/api/action":
            a = b.get("name")
            if DEMO:
                return {"ok": True, "msg": f"(예시 화면) '{a}' 버튼은 서버에서 실제로 동작합니다."}
            if a in ("halt", "resume", "plan", "snapshot", "reload"):
                return send_cmd(a)
            if a == "check":
                return save_check("check", run_check(False))
            if a == "order_test":
                if read_env().get("KIS_ENV", "paper") != "paper":
                    raise ValueError("주문 시험은 모의투자에서만 합니다")
                r = run_check(True)
                if r.get("ok"):
                    save_check("check", r)
                return save_check("order_test", r)
            if a == "tg_find":
                r = tg_find()
                if r.get("ok") and len(r.get("chats", {})) == 1 and not read_env().get("TELEGRAM_CHAT_ID"):
                    write_env({"TELEGRAM_CHAT_ID": next(iter(r["chats"]))})
                    r["msg"] += " → 채팅 번호를 저장했습니다."
                return r
            if a == "tg_test":
                return save_check("tg_test", tg_test())
            if a == "dart_test":
                return save_check("dart_test", dart_test())
            raise ValueError("없는 버튼")
        if path == "/api/flows":
            fd = active_dir()
            fl = read_json(fd / "flows.json", []) or []
            if "delete" in b:
                i = int(b["delete"])
                if 0 <= i < len(fl):
                    fl.pop(i)
            else:
                d = str(b.get("d", ""))
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                    raise ValueError("날짜 형식 YYYY-MM-DD")
                amt = float(str(b.get("amount", "0")).replace(",", ""))
                if amt == 0 or abs(amt) > 1e12:
                    raise ValueError("금액 확인(입금 +, 출금 −)")
                fl.append({"d": d, "amount": amt, "memo": str(b.get("memo", ""))[:60]})
                fl.sort(key=lambda x: x["d"])
            if not DEMO:
                write_json(fd / "flows.json", fl)
            return {"ok": True, "msg": "입출금 기록을 저장했습니다(수익률 계산에서 뺌)."}
        if path == "/api/password":
            if DEMO:
                return {"ok": True, "msg": "(예시 화면) 저장 안 함"}
            if not check_password(str(b.get("old", ""))):
                raise ValueError("지금 비밀번호가 틀렸습니다")
            nw = str(b.get("new", ""))
            if len(nw) < 10:
                raise ValueError("새 비밀번호는 10자 이상")
            set_password(nw)
            return {"ok": True, "msg": "비밀번호를 바꿨습니다. 다시 로그인하세요."}
        raise ValueError("없는 주소")


def serve(port: int) -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    print(f"자동매매 터미널: http://127.0.0.1:{port} (바깥은 Caddy HTTPS){' · 예시 화면' if DEMO else ''}", flush=True)
    srv.serve_forever()


# ─────────────────────────────── 예시 자료 ───────────────────────────────
def make_demo(home: Path) -> None:
    """화면 확인용 가짜 자료(실제 계좌·종목과 무관한 이름)."""
    import random
    random.seed(7)
    if home.exists():
        shutil.rmtree(home)
    fd = home / "data" / "paper-0000"
    for s in ("plans", "journal", "logs", "intraday", "cmd"):
        (fd / s).mkdir(parents=True, exist_ok=True)
    t = min(now().replace(microsecond=0) - dt.timedelta(seconds=3), now().replace(hour=15, minute=20, second=0, microsecond=0))
    if t.hour < 9 or t.date().weekday() >= 5:
        t = t.replace(hour=13, minute=42)
    d0 = dt.date(2026, 7, 1)
    eq, v, day = {}, 100_000_000.0, d0
    while day <= t.date():
        if day.weekday() < 5:
            v *= 1 + random.gauss(0.0011, 0.011)
            if day == dt.date(2026, 9, 1):
                v += 20_000_000
            eq[str(day)] = round(v)
        day += dt.timedelta(days=1)
    today = str(t.date())
    eq.pop(today, None)
    names = {"900001": "가상전자", "900002": "예시바이오", "900003": "샘플중공업", "900004": "모의소재"}
    owned = {"900001": {"qty": 120, "stop": 61800, "since": "2026-12-09", "name": "가상전자"},
             "900002": {"qty": 410, "stop": 18300, "since": "2026-12-14", "name": "예시바이오"},
             "900003": {"qty": 35, "stop": 214000, "since": "2026-12-16", "name": "샘플중공업"}}
    write_json(fd / "state.json", {"halt": False, "halt_reason": "", "owned": owned, "pending": {}, "eq_hist": eq, "init_done": True,
                                   "live_start": "2026-07-01", "jobs": {}, "err": 0})
    last = list(eq.values())[-1]
    tot = last * 1.004
    hold = {"900001": {"name": "가상전자", "qty": 120, "avg": 64100, "price": 68900, "value": 120 * 68900, "kind": "stock", "stop": 61800, "since": "2026-12-09"},
            "900002": {"name": "예시바이오", "qty": 410, "avg": 19650, "price": 19100, "value": 410 * 19100, "kind": "stock", "stop": 18300, "since": "2026-12-14"},
            "900003": {"name": "샘플중공업", "qty": 35, "avg": 226500, "price": 231000, "value": 35 * 231000, "kind": "stock", "stop": 214000, "since": "2026-12-16"},
            "133690": {"name": "나스닥100 ETF", "qty": int(tot * 0.3 / 152000), "avg": 148200, "price": 152000, "value": int(tot * 0.3 / 152000) * 152000, "kind": "etf"}}
    stock = sum(h["value"] for h in hold.values() if h["kind"] == "stock")
    bq = int((tot * 0.7 - stock) * 0.99 / 110500)
    hold["153130"] = {"name": "단기채 ETF", "qty": bq, "avg": 110200, "price": 110500, "value": bq * 110500, "kind": "etf"}
    cash = tot - sum(h["value"] for h in hold.values())
    snap = {"t": t.isoformat(timespec="seconds"), "total": tot, "managed": tot, "other": 0, "cash_d2": cash, "holdings": hold}
    intra, x = [], last
    for i in range(0, 283, 1):
        hh, mm = divmod(9 * 60 + i, 60)
        if (hh, mm) > (t.hour, t.minute):
            break
        x *= 1 + random.gauss(0.00002, 0.0009)
        intra.append({"t": f"{hh:02d}:{mm:02d}", "v": round(x)})
    intra[-1]["v"] = round(tot)
    (fd / "intraday" / f"{today}.jsonl").write_text("\n".join(json.dumps(r) for r in intra) + "\n")
    write_json(fd / "live.json", {"t": snap["t"], "env": "paper", "state": "작동 중", "halt": False, "halt_reason": "", "is_open": True,
                                  "session": ["09:00", "15:30"], "jobs": {"preopen": "done", "buys": "done", "cancel": "done", "sweep": "done"},
                                  "next": {"name": "sweep_pm", "t": "15:05"}, "plans": ["2026-12-16"], "live_start": "2026-07-01",
                                  "init_done": True, "err": 0, "snapshot": snap, "owned": owned, "pending": {}, "planning": False})
    write_json(home / "data" / "status.json", {"t": (now() - dt.timedelta(seconds=3)).isoformat(timespec="seconds"), "pid": 1, "state": "작동 중",
                                               "detail": "", "folder": "paper-0000", "env": "paper"})
    write_json(fd / "flows.json", [{"d": "2026-09-01", "amount": 20000000, "memo": "추가 입금"}])
    plan = {"asof": "2026-12-16", "next": "2026-12-17", "ddm": 1.0, "kr_idle": "BOND", "rebalance": False, "since": 18.4, "live_start": "2026-07-01",
            "weights": {"KR": 0.7, "NDX": 0.15, "MSTR": 0.15}, "fund": {"key": True, "cands": 9, "with": 9}, "market": {"KOSPI": "상승", "KOSDAQ": "조정"}, "slots": 3,
            "names": {f"{c}.KS": n for c, n in names.items()},
            "orders": [{"sym": "900004.KS", "g": "A", "limit": 15450, "stop": 14100, "w": 13.5, "close": 15020}],
            "backups": [{"sym": "900005.KS", "g": "B", "limit": 8730, "stop": 8010, "w": 9.0, "close": 8500}],
            "positions": [{"sym": "900001.KS", "exit": None, "ret": 7.5, "stop": 61800, "held": 6, "w": 11.8},
                          {"sym": "900002.KS", "exit": "10일 시간 손절", "ret": -2.8, "stop": 18300, "held": 3, "w": 11.2},
                          {"sym": "900003.KS", "exit": None, "ret": 2.0, "stop": 214000, "held": 1, "w": 11.5}]}
    plan["names"]["900005.KS"] = "가상화학"
    write_json(fd / "plans" / "2026-12-16.json", plan)
    J = [{"key": "preopen|900002|sell|10일 시간 손절", "job": "preopen", "code": "900002", "side": "sell", "qty": 410, "price": 0, "market": True,
          "why": "10일 시간 손절", "t": f"{today}T08:35:04", "stage": "intent"},
         {"key": "preopen|900002|sell|10일 시간 손절", "ok": True, "odno": "0000117", "t": f"{today}T08:35:05"},
         {"key": "buys|900004|buy|돌파 A", "job": "buys", "code": "900004", "side": "buy", "qty": 620, "price": 15450, "market": False,
          "why": "돌파 A", "t": f"{today}T09:00:33", "stage": "intent"},
         {"key": "buys|900004|buy|돌파 A", "ok": True, "odno": "0000131", "t": f"{today}T09:00:34"},
         {"key": "sweep|153130|buy|남은 현금", "job": "sweep", "code": "153130", "side": "buy", "qty": 21, "price": 110505, "market": False,
          "why": "남은 현금", "t": f"{today}T09:10:02", "stage": "intent"},
         {"key": "sweep|153130|buy|남은 현금", "ok": False, "err": "APBK0952 주문가능금액 초과(예시)", "t": f"{today}T09:10:02"}]
    (fd / "journal" / f"{today}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in J) + "\n")
    L = [f"{today} 08:35:05 주문 sell 900002 410주 시장가 (10일 시간 손절) → 0000117",
         f"{today} 08:35:05 텔레그램: 📤 시가 매도 주문: 예시바이오 410주 (10일 시간 손절)",
         f"{today} 09:00:34 주문 buy 900004 620주 15,450 (돌파 A) → 0000131",
         f"{today} 09:00:34 텔레그램: 📥 매수 주문(지정가, 6분 뒤 미체결 취소): / 모의소재 620주 @15,450(손절 14,100)",
         f"{today} 09:06:03 텔레그램: ✅ 매수 체결: 모의소재 620주 @15,380",
         f"{today} 09:10:02 주문 실패 buy 153130: APBK0952 주문가능금액 초과(예시)",
         f"{today} 13:20:11 대시보드 명령: snapshot"]
    (fd / "logs" / f"{today[:7]}.log").write_text("\n".join(L) + "\n", encoding="utf-8")
    (home / ".env").write_text("KIS_ENV=paper\nKIS_PAPER_APP_KEY=x\nKIS_PAPER_APP_SECRET=x\nKIS_PAPER_CANO=00000000\nTELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=1\n")


def main() -> int:
    global HOME, AUTH_F, DEMO
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["serve", "password", "demo"])
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    if a.cmd == "password":
        pw = new_password()
        print(f"새 비밀번호: {pw}\n(이 화면에만 한 번 보입니다. 바꾸려면 다시 실행하거나 대시보드 설정에서)")
        return 0
    if a.cmd == "demo":
        DEMO = True
        HOME = Path(tempfile.gettempdir()) / "tt-demo"
        AUTH_F = HOME / "dashboard.json"
        make_demo(HOME)
        serve(a.port or 8788)
        return 0
    if not AUTH_F.exists():
        print(f"새 비밀번호: {new_password()}  (한 번만 표시)", flush=True)
    serve(a.port or 8787)
    return 0


if __name__ == "__main__":
    sys.exit(main())
