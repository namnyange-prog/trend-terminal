# -*- coding: utf-8 -*-
"""
부동산(아파트) 추세 — 국토교통부 실거래가로 시군구별 가격지수를 만들고
주식 탭과 같은 방식(이동평균·트렌드 템플릿·거래량·상대강도)으로 봅니다.

데이터(공공데이터포털, 인증키 하나로 세 가지 활용신청)
  · 국토교통부_아파트 매매 실거래가 상세 자료   (매매: 2015년부터)
  · 국토교통부_아파트 전월세 실거래가 자료       (전세: 2021년부터, 전세가율용)
  · 행정안전부_법정동코드                       (시군구 목록·행정구역 개편 반영, 없으면 내장 목록)
  하루 호출 한도(개발계정 API당 10,000회) 안에서 최신 달부터 거꾸로 채우고, 이미 받은 달은 다시 받지 않습니다.
  최근 3개월은 하루 한 번 다시 받아 늦게 신고된 거래와 해제된 거래를 반영합니다.

가격지수: 같은 단지·같은 평형끼리 이전 거래와 비교한 변화율을 모아 회귀로 푸는 '반복매매' 방식
(케이스-쉴러 지수와 같은 원리). 그달 어떤 단지가 팔렸는지에 따라 출렁이는 평균 가격의 문제를 피합니다.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd
import requests

import re_codes as rc

KST = dt.timezone(dt.timedelta(hours=9))
TRADE_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
CODE_URL = "https://apis.data.go.kr/1741000/StanReginCd/getStanReginCdList"
TRADE_START = 201501
RENT_START = 202101
DAILY_BUDGET = int(os.environ.get("RE_DAILY_BUDGET", "9000"))   # API당 하루 10,000회 중 여유를 남김
WORKERS = int(os.environ.get("RE_WORKERS", "6"))
ROWS = 1000
REFRESH_MONTHS = 3          # 최근 3개월은 하루 한 번 다시 받음
NAME = "부동산"


class ApiError(RuntimeError):
    def __init__(self, msg: str, code: str = ""):
        super().__init__(msg)
        self.code = code


def api_key() -> str:
    k = (os.environ.get("MOLIT_API_KEY") or "").strip()
    if "%" in k:                     # '인코딩' 인증키를 넣은 경우
        k = urllib.parse.unquote(k)
    return k


# ─────────────────────────── 달 계산 ───────────────────────────
def ym_add(ym: int, n: int) -> int:
    y, m = divmod(ym, 100)
    t = y * 12 + (m - 1) + n
    return (t // 12) * 100 + t % 12 + 1


def ym_range(a: int, b: int) -> list:
    out, x = [], a
    while x <= b:
        out.append(x)
        x = ym_add(x, 1)
    return out


def now_ym() -> int:
    d = dt.datetime.now(KST)
    return d.year * 100 + d.month


def ym_str(ym: int) -> str:
    return f"{ym // 100}-{ym % 100:02d}"


def today() -> str:
    return dt.datetime.now(KST).date().isoformat()


# ─────────────────────────── HTTP ───────────────────────────
def _get(url: str, params: dict) -> str:
    """공공데이터포털 호출(시험 때 바꿔 끼움). 일시 오류는 세 번까지 다시 시도."""
    last = None
    for i in range(3):
        try:
            r = requests.get(url, params=params, timeout=40)
            if r.status_code == 429:
                raise ApiError("오늘 호출 한도를 다 썼습니다", "22")
            if r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.encoding = "utf-8"
            return r.text
        except requests.RequestException as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise ApiError(f"공공데이터포털 연결 실패: {last}", "NET")


_FATAL = {"20": "활용신청이 안 됐거나 승인 전입니다", "30": "등록되지 않은 인증키입니다", "31": "인증키 사용 기간이 끝났습니다",
          "12": "서비스 주소가 잘못됐거나 폐기됐습니다"}


def _check_error(text: str):
    t = text.lstrip()
    if "OpenAPI_ServiceResponse" in t[:300] or "<cmmMsgHeader>" in t:
        code = re.search(r"<returnReasonCode>(\d+)</returnReasonCode>", t)
        msg = re.search(r"<errMsg>([^<]*)</errMsg>", t)
        auth = re.search(r"<returnAuthMsg>([^<]*)</returnAuthMsg>", t)
        c = code.group(1) if code else ""
        m = (auth.group(1) if auth else "") or (msg.group(1) if msg else "오류")
        if c == "22" or "LIMITED" in m:
            raise ApiError("오늘 호출 한도를 다 썼습니다", "22")
        raise ApiError(f"{_FATAL.get(c, m)} ({m})", c or "ERR")


def parse_items(text: str):
    _check_error(text)
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError as e:
        raise ApiError(f"응답을 읽지 못했습니다: {text[:120]!r}", "PARSE") from e
    rc_ = (root.findtext(".//resultCode") or "").strip()
    if rc_ and rc_ not in ("00", "000", "0"):
        msg = (root.findtext(".//resultMsg") or "").strip()
        if rc_ in ("22",) or "LIMIT" in msg.upper():
            raise ApiError("오늘 호출 한도를 다 썼습니다", "22")
        raise ApiError(f"API 오류 {rc_}: {msg}", rc_)
    items = []
    for it in root.iter("item"):
        items.append({c.tag: (c.text or "").strip() for c in it})
    total = int((root.findtext(".//totalCount") or "0").strip() or 0)
    return items, total


def _f(it: dict, *names) -> str:
    for n in names:
        v = it.get(n)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _num(s: str) -> float:
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return float("nan")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def trade_row(it: dict, code: str):
    if _f(it, "cdealType", "해제여부") in ("O", "Y") or _f(it, "cdealDay", "해제사유발생일"):
        return None          # 해제된 거래
    price = _num(_f(it, "dealAmount", "거래금액"))
    area = _num(_f(it, "excluUseAr", "전용면적"))
    if not (price > 0 and area > 0):
        return None
    try:
        y, m, d = int(_f(it, "dealYear", "년")), int(_f(it, "dealMonth", "월")), int(_num(_f(it, "dealDay", "일")) or 0)
    except ValueError:
        return None
    fl = _num(_f(it, "floor", "층"))
    return {"code": code, "umd": _norm(_f(it, "umdNm", "법정동")), "jibun": _norm(_f(it, "jibun", "지번")),
            "apt": _f(it, "aptNm", "아파트"), "area": area, "floor": int(fl) if fl == fl else 0,
            "ym": y * 100 + m, "day": d, "price": int(price),
            "direct": "직거래" in _f(it, "dealingGbn", "거래유형"), "byear": int(_num(_f(it, "buildYear", "건축년도")) or 0)}


def rent_row(it: dict, code: str):
    dep = _num(_f(it, "deposit", "보증금액"))
    mon = _num(_f(it, "monthlyRent", "월세금액") or "0")
    area = _num(_f(it, "excluUseAr", "전용면적"))
    if not (dep > 0 and area > 0) or (mon == mon and mon > 0):
        return None          # 전세만(월세 0)
    try:
        y, m = int(_f(it, "dealYear", "년")), int(_f(it, "dealMonth", "월"))
    except ValueError:
        return None
    return {"code": code, "umd": _norm(_f(it, "umdNm", "법정동")), "jibun": _norm(_f(it, "jibun", "지번")),
            "apt": _f(it, "aptNm", "아파트"), "area": area, "ym": y * 100 + m, "dep": dep}


# ─────────────────────────── 저장소 ───────────────────────────
class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        (self.root / "trade").mkdir(parents=True, exist_ok=True)
        (self.root / "rent").mkdir(parents=True, exist_ok=True)
        self.mf_path = self.root / "manifest.json"
        try:
            self.mf = json.loads(self.mf_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.mf = {}
        self.mf.setdefault("done", {"trade": {}, "rent": {}})
        self.mf.setdefault("usage", {})
        self.lock = threading.Lock()

    def save(self):
        u = self.mf["usage"]
        for d in sorted(u)[:-7]:
            u.pop(d, None)
        tmp = self.mf_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.mf, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.mf_path)

    def used(self, kind: str) -> int:
        return int(self.mf["usage"].get(today(), {}).get(kind, 0))

    def add_use(self, kind: str, n: int):
        with self.lock:
            d = self.mf["usage"].setdefault(today(), {})
            d[kind] = int(d.get(kind, 0)) + n

    def write_month(self, kind: str, ym: int, codes: set, rows: list):
        """그달 파일에서 이번에 받은 코드의 줄을 새 자료로 바꿉니다."""
        fn = self.root / kind / f"{ym}.parquet"
        new = pd.DataFrame(rows)
        if kind == "rent" and not new.empty:
            new["ab"] = new["area"].round().astype("int16")
            new = (new.groupby(["code", "umd", "jibun", "apt", "ab", "ym"], as_index=False)
                   .agg(n=("dep", "size"), dep=("dep", "median")))
        if fn.exists():
            old = pd.read_parquet(fn)
            old = old[~old["code"].isin(codes)]
            new = pd.concat([old, new], ignore_index=True) if not new.empty else old
        if new.empty:
            new = pd.DataFrame(columns=["code"])
        new.to_parquet(fn, index=False)

    def load(self, kind: str) -> pd.DataFrame:
        """모든 달 파일을 하나로. 글자 열은 범주형으로 읽어 메모리를 아낍니다(수백만 건)."""
        import pyarrow as pa
        import pyarrow.parquet as pq
        tabs = []
        for fn in sorted((self.root / kind).glob("*.parquet")):
            try:
                t = pq.read_table(fn)
            except Exception:  # noqa: BLE001
                continue
            if t.num_rows == 0 or "umd" not in t.column_names:
                continue
            if "ym" not in t.column_names:
                t = t.append_column("ym", pa.array([int(fn.stem)] * t.num_rows, pa.int64()))
            tabs.append(t)
        if not tabs:
            return pd.DataFrame()
        try:
            t = pa.concat_tables(tabs, promote_options="default")
        except TypeError:
            t = pa.concat_tables(tabs, promote=True)
        return t.to_pandas(strings_to_categorical=True)


# ─────────────────────────── 시군구 목록 ───────────────────────────
def _walk(o, key):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                yield v
            else:
                yield from _walk(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v, key)


def fetch_codes(key: str, log=print) -> dict:
    """행정안전부 법정동코드 → 현재 시군구(5자리)와 그 안의 동·읍·면·리 이름."""
    rows, page, total = [], 1, None
    while True:
        txt = _get(CODE_URL, {"ServiceKey": key, "pageNo": page, "numOfRows": 1000, "type": "json"})
        if txt.lstrip().startswith("<"):
            _check_error(txt)
            raise ApiError("법정동코드 응답 형식이 다릅니다", "PARSE")
        j = json.loads(txt)
        if total is None:
            tc = [x for x in _walk(j, "totalCount")]
            total = int(tc[0]) if tc else 0
            res = [x for x in _walk(j, "resultCode")]
            if res and str(res[0]) not in ("INFO-0", "INFO-000", "00", "0"):
                raise ApiError(f"법정동코드 API 오류: {res[0]}", str(res[0]))
        got = [r for lst in _walk(j, "row") for r in (lst if isinstance(lst, list) else [lst])]
        rows += got
        if not got or len(rows) >= (total or 0) or page > 80:
            break
        page += 1
    sgg, dong = {}, {}
    for r in rows:
        rc_ = str(r.get("region_cd") or "")
        nm = str(r.get("locatadd_nm") or "").strip()
        if len(rc_) != 10 or not nm:
            continue
        s5, umd, ri = rc_[:5], rc_[5:8], rc_[8:10]
        if rc_[2:5] == "000":
            continue
        tok = nm.split()
        if umd == "000" and ri == "00":
            sgg[s5] = nm
        else:
            dong.setdefault(s5, set()).add(_norm(tok[-1]))
            if ri != "00" and len(tok) >= 2:
                dong[s5].add(_norm(tok[-2]))
    # 일반구가 있는 시(예: 수원시 41110)는 빼고 구 코드만
    parents = {c for c in sgg if c.endswith("0") and any(o != c and o[:4] == c[:4] for o in sgg)}
    for c in parents:
        sgg.pop(c, None)
    log(f"  · 법정동코드: 시군구 {len(sgg)}곳")
    return {"fetched": today(), "sgg": sgg, "dong": {k: sorted(v) for k, v in dong.items()}}


def load_codes(root: Path, key: str, log=print, force=False) -> dict:
    fn = Path(root) / "codes.json"
    cur = None
    try:
        cur = json.loads(fn.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    fresh = cur and cur.get("fetched") and (dt.date.fromisoformat(today()) - dt.date.fromisoformat(cur["fetched"])).days < 30
    if key and (force or not fresh):
        try:
            cur = fetch_codes(key, log)
            fn.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        except ApiError as e:
            log(f"  · 법정동코드를 받지 못했습니다({e}). {'지난번 목록' if cur else '내장 목록'}을 씁니다."
                + (" '행정안전부_법정동코드' 활용신청을 하면 행정구역 개편이 자동 반영됩니다." if e.code in ("20", "30") else ""))
    if not cur or not cur.get("sgg"):
        cur = {"fetched": None, "sgg": dict(rc.BASE), "dong": {}, "builtin": True}
    return cur


def query_plan(codes: dict) -> dict:
    """코드별 조회 기간: {code: (첫 연월, 끝 연월, 이름)}"""
    cur = codes["sgg"]
    plan = {c: (rc.START.get(c, 0), 999999, n) for c, n in cur.items()}
    for c, n in rc.BASE.items():
        if c not in plan:
            plan[c] = (rc.START.get(c, 0), rc.BASE_GONE_END, n)
    for c, (n, end) in rc.OLD.items():
        if c not in plan:
            plan[c] = (0, end, n)
    return plan


# ─────────────────────────── 받기 ───────────────────────────
def _fetch(kind: str, key: str, code: str, ym: int):
    url = TRADE_URL if kind == "trade" else RENT_URL
    rows, page, calls = [], 1, 0
    while True:
        txt = _get(url, {"serviceKey": key, "LAWD_CD": code, "DEAL_YMD": str(ym), "pageNo": page, "numOfRows": ROWS})
        calls += 1
        items, total = parse_items(txt)
        f = trade_row if kind == "trade" else rent_row
        for it in items:
            r = f(it, code)
            if r is not None and r["ym"] == ym:
                rows.append(r)
        if page * ROWS >= total or not items or page >= 30:
            break
        page += 1
    return rows, calls


def update(root: Path, log=print, progress=None, key: str | None = None) -> dict:
    """빠진 달을 최신 달부터 채우고 최근 3개월을 다시 받습니다. 하루 한도를 넘지 않습니다."""
    key = key if key is not None else api_key()
    st = Store(root)
    if not key:
        return {"skipped": "no_key"}
    codes = load_codes(root, key, log)
    plan = query_plan(codes)
    cur = now_ym()
    stats = {}
    for kind, start in (("trade", TRADE_START), ("rent", RENT_START)):
        done = st.mf["done"][kind]
        months = ym_range(start, cur)
        recent = set(months[-REFRESH_MONTHS:])
        tasks = []
        for ym in reversed(months):
            for c, (a, b, _n) in plan.items():
                if not (a <= ym <= b):
                    continue
                k = f"{c}|{ym}"
                last = done.get(k)
                if last is None or (ym in recent and last != today()):
                    tasks.append((0 if ym in recent else 1, -ym, c, ym))
        tasks.sort()
        budget = max(0, DAILY_BUDGET - st.used(kind))
        total_all = sum(1 for ym in months for c, (a, b, _n) in plan.items() if a <= ym <= b)
        if not tasks:
            stats[kind] = {"todo": 0, "done": total_all, "total": total_all, "calls": 0}
            continue
        log(f"  · {'매매' if kind == 'trade' else '전월세'}: 받을 {len(tasks):,}건 (오늘 남은 호출 {budget:,}회)")
        by_month: dict = {}
        calls = ok = 0
        stop = threading.Event()
        fatal: list = []

        def job(t):
            if stop.is_set():
                return t, None, 0, None
            try:
                rows, n = _fetch(kind, key, t[2], t[3])
                return t, rows, n, None
            except ApiError as e:
                return t, None, 1, e

        it = iter(tasks)
        with ThreadPoolExecutor(WORKERS) as ex:
            futs = set()
            while True:
                while len(futs) < WORKERS * 2 and calls + len(futs) < budget and not stop.is_set():
                    t = next(it, None)
                    if t is None:
                        break
                    futs.add(ex.submit(job, t))
                if not futs:
                    break
                fin = next(as_completed(futs))
                futs.discard(fin)
                t, rows, n, err = fin.result()
                calls += n
                if err is not None:
                    if err.code == "22":
                        if not stop.is_set():
                            log("  · 오늘 호출 한도에 닿아 여기까지 받습니다(내일 이어서).")
                            st.add_use(kind, DAILY_BUDGET)
                        stop.set()
                    elif err.code in ("20", "30", "31", "12"):
                        fatal.append(err)
                        stop.set()
                    else:
                        log(f"  · {t[2]} {ym_str(t[3])} 실패: {err}")
                    continue
                if rows is None:
                    continue
                by_month.setdefault(t[3], {}).setdefault(t[2], rows)
                ok += 1
                if progress and ok % 50 == 0:
                    progress({"done": ok, "total": min(len(tasks), budget), "note": f"{'매매' if kind == 'trade' else '전월세'} 실거래"})
                if ok % 500 == 0:   # 중간 저장(도중에 끊겨도 받은 만큼은 남게)
                    _flush(st, kind, by_month)
        _flush(st, kind, by_month)
        st.add_use(kind, calls)
        st.save()
        if fatal:
            e = fatal[0]
            name = "아파트 매매 실거래가 상세 자료" if kind == "trade" else "아파트 전월세 실거래가 자료"
            msg = f"국토교통부 '{name}': {e}. 공공데이터포털에서 활용신청을 확인하세요."
            if kind == "trade":
                raise ApiError(msg, e.code)
            log("  · " + msg + " (전세가율 없이 계속합니다)")
        left = len(tasks) - ok
        stats[kind] = {"todo": left, "done": total_all - left, "total": total_all, "calls": calls}
        log(f"  · {'매매' if kind == 'trade' else '전월세'}: {ok:,}건 받음 · 호출 {calls:,}회 · 남은 {left:,}건")
    st.mf["last_update"] = dt.datetime.now(KST).isoformat(timespec="minutes")
    st.mf["progress"] = stats
    st.save()
    return stats


def _flush(st: Store, kind: str, by_month: dict):
    for ym, per in list(by_month.items()):
        rows = [r for lst in per.values() for r in lst]
        st.write_month(kind, ym, set(per), rows)
        for c in per:
            st.mf["done"][kind][f"{c}|{ym}"] = today()
    by_month.clear()
    st.save()


# ─────────────────────────── 지역 정리 ───────────────────────────
def _sgg_part(full: str) -> list:
    return (full or "").split(" ")[1:]


def build_dispmap(codes: dict, pairs: pd.DataFrame) -> dict:
    """옛 코드로 신고된 거래를 지금의 시군구로 옮깁니다(같은 동 이름 + 같은 시도 계열 + 같은 이름 우선)."""
    cur = codes["sgg"]
    dong_idx: dict = {}
    for c, ds in (codes.get("dong") or {}).items():
        if c in cur:
            for d in ds:
                dong_idx.setdefault(d, []).append(c)
    names = {**{c: n for c, (n, _e) in rc.OLD.items()}, **rc.BASE, **cur}
    out = {}
    for code, umd in pairs.itertuples(index=False):
        if code in cur or not dong_idx:
            out[(code, umd)] = code
            continue
        old = names.get(code, "")
        cands = dong_idx.get(umd, [])
        keys = rc.sido_keys(old)
        cands = [c for c in cands if rc.sido_keys(cur[c]) & keys] or []
        pick = None
        if len(cands) == 1:
            pick = cands[0]
        elif cands:
            sp = _sgg_part(old)
            same = [c for c in cands if _sgg_part(cur[c]) == sp] or [c for c in cands if sp and _sgg_part(cur[c])[-1:] == sp[-1:]]
            city = [c for c in cands if sp and _sgg_part(cur[c])[:1] == sp[:1]]
            for grp in (same, city):
                if len(grp) == 1:
                    pick = grp[0]
                    break
        out[(code, umd)] = pick or code
    return out


def region_meta(code: str, codes: dict) -> dict:
    cur = codes["sgg"]
    full = cur.get(code) or rc.BASE.get(code) or (rc.OLD.get(code) or ("", 0))[0] or code
    sido = rc.sido_short(full)
    sp = _sgg_part(full)
    return {"code": code, "full": full, "name": " ".join(sp) or full, "sido": sido,
            "grp": "서울" if sido == "서울" else ("수도권" if sido in rc.CAPITAL else "지방")}


# ─────────────────────────── 지수 ───────────────────────────
def repeat_sales(pairs: pd.DataFrame, T: int, lam: float = 0.15):
    """pairs: a, b(달 번호), y(로그 변화), w(가중치) → 달별 로그 지수(첫 자료 달 = 0). 자료 전은 NaN."""
    if pairs.empty:
        return np.full(T, np.nan), np.zeros(T)
    a = pairs["a"].to_numpy(int)
    b = pairs["b"].to_numpy(int)
    y = pairs["y"].to_numpy(float)
    w = pairs["w"].to_numpy(float)
    L = np.zeros((T, T))
    rhs = np.zeros(T)
    np.add.at(L, (a, a), w)
    np.add.at(L, (b, b), w)
    np.add.at(L, (a, b), -w)
    np.add.at(L, (b, a), -w)
    np.add.at(rhs, b, w * y)
    np.add.at(rhs, a, -w * y)
    diag = np.diag(L).copy()
    first = int(min(a.min(), b.min()))
    lastm = int(max(a.max(), b.max()))
    act = np.arange(first, lastm + 1)
    med = float(np.median(diag[act][diag[act] > 0])) if (diag[act] > 0).any() else 1.0
    # 2차 차분 평활(자료가 적은 달은 이웃 달을 따라가게)
    n = len(act)
    if n >= 3:
        D = np.zeros((n - 2, n))
        for i in range(n - 2):
            D[i, i:i + 3] = (1, -2, 1)
        P = lam * med * (D.T @ D)
        L[np.ix_(act, act)] += P
    L[np.ix_(act, act)] += np.eye(n) * 1e-9 * med
    sub = act[1:]
    beta = np.full(T, np.nan)
    beta[first] = 0.0
    if len(sub):
        try:
            sol = np.linalg.solve(L[np.ix_(sub, sub)], rhs[sub])
        except np.linalg.LinAlgError:
            sol = np.linalg.lstsq(L[np.ix_(sub, sub)], rhs[sub], rcond=None)[0]
        beta[sub] = sol
    return beta, diag


def _months(cur: int) -> list:
    return ym_range(TRADE_START, cur)


def prep_trades(tr: pd.DataFrame, dmap: dict, months: list):
    mi = {ym: i for i, ym in enumerate(months)}
    tr = tr[tr["ym"].isin(mi)].copy()
    dm = pd.DataFrame([(c, u, d) for (c, u), d in dmap.items()], columns=["code", "umd", "disp"])
    tr = tr.merge(dm, on=["code", "umd"], how="left")
    tr["disp"] = tr["disp"].astype(object).where(tr["disp"].notna(), tr["code"].astype(str))
    # 옛 코드·새 코드로 같은 거래가 두 번 들어온 경우만 지웁니다(같은 지역 안에서만 비교)
    tr = tr.drop_duplicates(["disp", "umd", "jibun", "apt", "area", "floor", "ym", "day", "price"]).reset_index(drop=True)
    tr = tr.drop(columns=[c for c in ("code", "floor") if c in tr.columns])
    tr["mi"] = tr["ym"].map(mi).astype("int32")
    tr["ab"] = tr["area"].round().astype("int32")
    tr["cx"] = tr.groupby(["disp", "umd", "jibun", "apt"], sort=False, observed=True).ngroup().astype("int64")   # 단지 번호
    tr["seg"] = tr["cx"] * 1000 + tr["ab"]                                                                 # 단지·평형 번호
    tr["lp"] = np.log(tr["price"].astype(float))
    return tr


def seg_pairs(tr: pd.DataFrame) -> pd.DataFrame:
    x = tr[~tr["direct"]]
    med = x.groupby(["seg", "mi"])["lp"].transform("median")
    x = x[(x["lp"] - med).abs() <= 0.4]
    g = x.groupby(["seg", "mi"], as_index=False).agg(disp=("disp", "first"), n=("lp", "size"), lp=("lp", "mean"))
    g = g.sort_values(["seg", "mi"])
    same = g["seg"].eq(g["seg"].shift(1))
    p = pd.DataFrame({"disp": g["disp"], "a": g["mi"].shift(1), "b": g["mi"], "y": g["lp"] - g["lp"].shift(1),
                      "na": g["n"].shift(1), "nb": g["n"]})[same]
    p = p[(p["b"] - p["a"]) <= 60].dropna()
    p["a"] = p["a"].astype(int)
    p["b"] = p["b"].astype(int)
    p["w"] = (p["na"] * p["nb"] / (p["na"] + p["nb"])) / (1 + (p["b"] - p["a"]) / 24)
    return p


def _ma(v: np.ndarray, n: int) -> np.ndarray:
    s = pd.Series(v)
    return s.rolling(n, min_periods=n).mean().to_numpy()


def _pct(a, b):
    return (a / b - 1) * 100 if (a == a and b == b and b) else None


def indicators(idx: np.ndarray, vol: np.ndarray, t: int) -> dict:
    """t = 마지막 완성 달 번호."""
    ma6, ma12, ma24 = _ma(idx, 6), _ma(idx, 12), _ma(idx, 24)
    I = idx[t]
    w36 = idx[max(0, t - 35):t + 1]
    hi36 = np.nanmax(w36) if np.isfinite(w36).any() else np.nan
    lo36 = np.nanmin(w36) if np.isfinite(w36).any() else np.nan

    def at(arr, k):
        return arr[k] if 0 <= k < len(arr) else np.nan
    r = {k: (I / at(idx, t - k) - 1) if at(idx, t - k) == at(idx, t - k) else np.nan for k in (3, 6, 9, 12)}
    raw = 0.4 * r[3] + 0.2 * r[6] + 0.2 * r[9] + 0.2 * r[12]
    v3 = np.nanmean(vol[t - 2:t + 1]) if t >= 2 else np.nan
    v12 = np.nanmean(vol[t - 14:t - 2]) if t >= 14 else np.nan
    checks = [
        ("지수가 12·24개월선 위", bool(I > ma12[t] and I > ma24[t]), _pct(I, ma24[t])),
        ("12개월선이 24개월선 위", bool(ma12[t] > ma24[t]), _pct(ma12[t], ma24[t])),
        ("24개월선 상승 중(3개월 전보다 높음)", bool(ma24[t] > at(ma24, t - 3)), _pct(ma24[t], at(ma24, t - 3))),
        ("6개월선이 12개월선 위", bool(ma6[t] > ma12[t]), _pct(ma6[t], ma12[t])),
        ("지수가 6개월선 위", bool(I > ma6[t]), _pct(I, ma6[t])),
        ("3년 저점보다 10% 이상 위", bool(I >= lo36 * 1.10), _pct(I, lo36)),
        ("3년 고점에서 5% 이내", bool(I >= hi36 * 0.95), _pct(I, hi36)),
    ]
    return {"ma6": ma6, "ma12": ma12, "ma24": ma24, "raw": raw, "r3": r[3], "r6": r[6], "r12": r[12],
            "dd": _pct(I, hi36), "vol3": v3, "volr": (v3 / v12) if (v12 and v12 == v12 and v12 > 0) else np.nan,
            "checks": checks}


def classify(ind: dict, rs: int | None, thin: bool) -> tuple:
    if thin:
        return "자료 부족", 0
    ok = [c[1] for c in ind["checks"]] + [bool(rs is not None and rs >= 70)]
    tt = sum(ok)
    up = ok[0] and ok[1] and ok[2]
    r6 = ind["r6"]
    flat = r6 == r6 and abs(r6) <= 0.03
    if up:
        return "상승 추세", tt
    if (ind["dd"] or 0) <= -8 and flat and (ind["volr"] or 0) >= 1.2:
        return "바닥 다지기", tt
    c = ind["checks"]
    if not c[0][1] and not c[1][1] and not c[2][1]:
        return "하락", tt
    return "횡보", tt


def jeonse_series(tr: pd.DataFrame, rent: pd.DataFrame, dmap: dict, months: list, groups: dict) -> dict:
    """전세가율(%): 최근 6개월 안에 매매·전세가 모두 있는 같은 단지·평형의 전세가÷매매가, 지역 중앙값."""
    out = {g: np.full(len(months), np.nan) for g in groups}
    if rent is None or rent.empty or tr.empty:
        return out
    mi = {ym: i for i, ym in enumerate(months)}
    rent = rent[rent["ym"].isin(mi)].copy()
    rent["mi"] = rent["ym"].map(mi).astype(int)
    cxm = tr[["disp", "umd", "jibun", "apt", "cx"]].drop_duplicates(["disp", "umd", "jibun", "apt"])
    for c in ("disp", "umd", "jibun", "apt"):
        rent[c] = rent[c].astype(str)
        cxm[c] = cxm[c].astype(str)
    rent = rent.merge(cxm, on=["disp", "umd", "jibun", "apt"], how="inner")
    rent["seg"] = rent["cx"].astype("int64") * 1000 + rent["ab"].astype("int64")
    sale = tr[~tr["direct"]].groupby(["seg", "mi"], as_index=False).agg(disp=("disp", "first"), p=("price", "median"))
    rseg = rent.groupby(["seg", "mi"], as_index=False).agg(d=("dep", "median"))
    seg2grp = {}
    for gname, codes in groups.items():
        for c in codes:
            seg2grp.setdefault(c, []).append(gname)
    first = mi.get(RENT_START, 0) + 5
    for t in range(first, len(months)):
        s = sale[(sale["mi"] > t - 6) & (sale["mi"] <= t)].groupby("seg").agg(disp=("disp", "first"), p=("p", "median"))
        r = rseg[(rseg["mi"] > t - 6) & (rseg["mi"] <= t)].groupby("seg")["d"].median()
        j = s.join(r, how="inner")
        if j.empty:
            continue
        j["ratio"] = j["d"] / j["p"] * 100
        j = j[(j["ratio"] > 10) & (j["ratio"] < 150)]
        per = j.groupby("disp")["ratio"].agg(["median", "size"])
        allr = {}
        for disp, row in per.iterrows():
            for gname in seg2grp.get(disp, []):
                allr.setdefault(gname, []).append((row["median"], row["size"]))
        for gname, lst in allr.items():
            n = sum(x[1] for x in lst)
            if n >= 5:
                out[gname][t] = float(np.average([x[0] for x in lst], weights=[x[1] for x in lst]))
    return out


def newhigh_flags(tr: pd.DataFrame) -> pd.Series:
    """같은 단지·평형의 이전 달까지 최고가 이상이면 신고가(이전 거래가 있는 경우만)."""
    x = tr[~tr["direct"]]
    sm = x.groupby(["seg", "mi"])["price"].max().reset_index().sort_values(["seg", "mi"])
    sm["prior"] = sm.groupby("seg")["price"].cummax().groupby(sm["seg"]).shift(1)
    m = x[["seg", "mi", "price"]].reset_index().merge(sm[["seg", "mi", "prior"]], on=["seg", "mi"], how="left").set_index("index")
    prior = m["prior"]
    return pd.DataFrame({"has": prior.notna(), "hi": (m["price"] >= prior * 0.999) & prior.notna()}, index=m.index)


def eok(v) -> str:
    """만원 → '12억 3,500' 표시."""
    if v is None or v != v:
        return "—"
    v = int(round(v))
    e, m = divmod(v, 10000)
    if e and m:
        return f"{e}억 {m:,}"
    return f"{e}억" if e else f"{m:,}만"


def complex_table(xr: pd.DataFrame, oldmed: dict) -> pd.DataFrame:
    """최근 3개월 단지별 요약(거래 수, 신고가 수, 마지막 거래, 1년 전 대비). 신고가 많은 순."""
    if xr.empty:
        return pd.DataFrame()
    x = xr.sort_values(["mi", "day"]).copy()
    x["hi1"] = x["hi"].eq(True).astype(int)
    g = x.groupby("cx", sort=False)
    agg = g.agg(n=("price", "size"), hi=("hi1", "sum"))
    last = g.tail(1).set_index("cx")[["disp", "apt", "umd", "price", "area", "ym", "day", "seg", "byear"]]
    t = last.join(agg)
    om = t["seg"].map(oldmed)
    t["chg12"] = (t["price"] / om - 1) * 100
    return t.sort_values(["hi", "n"], ascending=False)


def complexes(ct: pd.DataFrame, disp_codes: set, top: int = 15) -> list:
    if ct is None or ct.empty:
        return []
    x = ct[ct["disp"].isin(disp_codes)].head(top)
    out = []
    for r in x.itertuples():
        out.append({"apt": str(r.apt), "umd": str(r.umd), "n": int(r.n), "hi": int(r.hi), "last": eok(r.price), "price": int(r.price),
                    "area": round(float(r.area), 1), "date": f"{r.ym // 100}-{r.ym % 100:02d}-{int(r.day):02d}",
                    "chg12": round(float(r.chg12), 1) if r.chg12 == r.chg12 else None, "byear": int(r.byear or 0) or None})
    return out


def _clean(v, d=2):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return None if (f != f or math.isinf(f)) else round(f, d)


def build(root: Path, out_dir: Path, log=print) -> dict:
    """받아 둔 실거래로 지수·지표를 계산해 results.json 과 c/{코드}.json 을 씁니다."""
    root, out_dir = Path(root), Path(out_dir)
    st = Store(root)
    tr0 = st.load("trade")
    if tr0.empty:
        raise RuntimeError("아직 받은 실거래 자료가 없습니다. 국토부 인증키(MOLIT_API_KEY)를 넣고 스캔하세요.")
    codes = load_codes(root, "", log)
    cur = now_ym()
    months = _months(cur)
    T = len(months)
    tlast = T - 2                                   # 이번 달은 신고가 다 안 들어와서 '잠정'
    pairs = tr0[["code", "umd"]].drop_duplicates()
    dmap = build_dispmap(codes, pairs)
    tr = prep_trades(tr0, dmap, months)
    del tr0
    log(f"  · 실거래 {len(tr):,}건 · {tr['ym'].min()}~{tr['ym'].max()}")
    sp = seg_pairs(tr)
    vol = tr.groupby(["disp", "mi"]).size()
    # 화면에 낼 지역: 최근 6개월 거래가 있는 곳
    recent = tr[tr["mi"] >= T - 7].groupby("disp").size()
    disps = sorted(c for c in recent.index if recent[c] > 0)
    metas = {c: region_meta(c, codes) for c in disps}
    groups = {c: [c] for c in disps}
    agg_def = [("KR", "전국", lambda m: True), ("CAP", "수도권", lambda m: m["grp"] in ("서울", "수도권")),
               ("LOC", "지방", lambda m: m["grp"] == "지방")]
    sidos = sorted({m["sido"] for m in metas.values()})
    for code, name, f in agg_def:
        groups[code] = [c for c in disps if f(metas[c])]
    for s in sidos:
        groups["S_" + s] = [c for c in disps if metas[c]["sido"] == s]
    agg_names = {"KR": "전국", "CAP": "수도권", "LOC": "지방", **{"S_" + s: s for s in sidos}}
    # 지수
    idx, pairn = {}, {}
    pg = {k: v for k, v in sp.groupby("disp")}
    for g, members in groups.items():
        parts = [pg[c] for c in members if c in pg]
        sub = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        beta, diag = repeat_sales(sub, T)
        idx[g] = 100 * np.exp(beta)
        pairn[g] = sub.groupby("b").size().reindex(range(T), fill_value=0).to_numpy() if len(sub) else np.zeros(T)
    volg = {}
    vol_codes = set(vol.index.get_level_values(0))
    for g, members in groups.items():
        v = np.zeros(T)
        for c in members:
            if c in vol_codes:
                s = vol.loc[c]
                v[s.index.to_numpy()] += s.to_numpy()
        volg[g] = v
    # 전세가율·신고가
    try:
        rent = st.load("rent")
        if not rent.empty:
            rp = rent[["code", "umd"]].drop_duplicates()
            dmr = build_dispmap(codes, rp)
            dm = pd.DataFrame([(c, u, d) for (c, u), d in dmr.items()], columns=["code", "umd", "disp"])
            rent = rent.merge(dm, on=["code", "umd"], how="left")
            rent["disp"] = rent["disp"].astype(object).where(rent["disp"].notna(), rent["code"].astype(str))
        js = jeonse_series(tr, rent, {}, months, groups)
    except Exception as e:  # noqa: BLE001
        log(f"  · 전세가율 계산 실패: {e}")
        js = {g: np.full(T, np.nan) for g in groups}
    nh = newhigh_flags(tr)
    trn = tr[["disp", "mi"]].join(nh, how="inner")
    nh_m = trn[trn["has"].eq(True)].groupby(["disp", "mi"])["hi"].agg(["sum", "size"])
    nh_codes = set(nh_m.index.get_level_values(0))
    vol_codes = set(vol.index.get_level_values(0))
    xr = tr[(tr["mi"] > tlast - 3) & (tr["mi"] <= tlast)].join(nh, how="left")
    del trn
    oldmed = tr[tr["mi"].between(tlast - 13, tlast - 11) & ~tr["direct"]].groupby("seg")["price"].median().to_dict()
    ctab = complex_table(xr, oldmed)
    # 지표
    ind, rsraw, thin = {}, {}, {}
    for g in groups:
        v = idx[g]
        valid = np.isfinite(v[:tlast + 1]).sum()
        p3 = pairn[g][max(0, tlast - 2):tlast + 1].sum()
        thin[g] = bool(valid < 30 or p3 < 15)
        ind[g] = indicators(v, volg[g], tlast) if valid >= 3 else None
        if ind[g] is not None and not thin[g] and ind[g]["raw"] == ind[g]["raw"]:
            rsraw[g] = ind[g]["raw"]
    regs = [g for g in disps if g in rsraw]
    ranks = pd.Series({g: rsraw[g] for g in regs}).rank(pct=True) if regs else pd.Series(dtype=float)
    allr = pd.Series(rsraw)

    def rating(g):
        if g not in rsraw:
            return None
        if g in ranks.index:
            return int(min(99, max(1, round(ranks[g] * 99))))
        return int(min(99, max(1, round((allr.loc[regs] < rsraw[g]).mean() * 99)))) if regs else None
    times = [f"{ym // 100}-{ym % 100:02d}-01" for ym in months]
    kr = idx["KR"]
    c_dir = out_dir / "c"
    c_dir.mkdir(parents=True, exist_ok=True)
    rows, aggs = [], []
    for g in groups:
        I = ind[g]
        if I is None:
            continue
        rs = rating(g)
        status, tt = classify(I, rs, thin[g])
        nhs = None
        mem = groups[g]
        s_hi = s_n = 0
        for c in mem:
            if c in nh_codes:
                q = nh_m.loc[c]
                q = q[(q.index > tlast - 3) & (q.index <= tlast)]
                s_hi += q["sum"].sum()
                s_n += q["size"].sum()
        nhs = s_hi / s_n * 100 if s_n >= 5 else None
        jv = js[g][tlast] if g in js else np.nan
        volr = I["volr"]
        score = None
        if not thin[g] and rs is not None:
            score = (0.40 * rs + 0.25 * tt / 8 * 100 + 0.15 * float(np.clip(((volr if volr == volr else 1) - 0.6) / 1.2, 0, 1)) * 100
                     + 0.20 * float(np.clip((nhs or 0) / 50, 0, 1)) * 100)
        meta = metas.get(g) or {"code": g, "full": agg_names.get(g, g), "name": agg_names.get(g, g), "sido": "", "grp": "집계"}
        row = {**meta, "status": status, "tt": tt, "rs": rs, "score": _clean(score, 1), "chg3": _clean(I["r3"] * 100 if I["r3"] == I["r3"] else None, 1),
               "chg12": _clean(I["r12"] * 100 if I["r12"] == I["r12"] else None, 1), "dd": _clean(I["dd"], 1),
               "vol3": _clean(I["vol3"], 0), "volr": _clean(volr, 2), "jeonse": _clean(jv, 1), "newhigh": _clean(nhs, 1),
               "idx": _clean(idx[g][tlast], 1), "thin": thin[g], "agg": g not in metas}
        (rows if g in metas else aggs).append(row)
        # 차트
        v = idx[g]
        bench = kr
        rsl = v / bench * 100
        base = next((i for i in range(T) if np.isfinite(rsl[i])), None)
        if base is not None:
            rsl = rsl / rsl[base] * 100
        rsma = _ma(rsl, 6)

        def ser(arr, d=2, upto=T):
            return [{"time": times[i], "value": round(float(arr[i]), d)} for i in range(upto) if np.isfinite(arr[i])]
        band = []
        for i in range(T):
            if np.isfinite(I["ma24"][i]) and np.isfinite(v[i]):
                ok = bool(v[i] > I["ma12"][i] and v[i] > I["ma24"][i] and I["ma12"][i] > I["ma24"][i]
                          and i >= 3 and I["ma24"][i] > I["ma24"][i - 3])
                band.append({"time": times[i], "ok": ok})
        mem_set = set(mem)
        chart = {
            "meta": {**meta, "agg": g not in metas, "members": len(mem)},
            "last_month": ym_str(months[tlast]), "partial_month": ym_str(months[-1]),
            "status": status, "tt": tt, "rs_rating": rs, "score": row["score"], "thin": thin[g],
            "metrics": {k: row[k] for k in ("chg3", "chg12", "dd", "vol3", "volr", "jeonse", "newhigh", "idx")},
            "checks": [{"k": k, "ok": ok, "v": _clean(val, 1)} for k, ok, val in I["checks"]]
                      + [{"k": "상대강도 70 이상(전국 시군구 중)", "ok": bool(rs is not None and rs >= 70), "rs": rs}],
            "series": {
                "idx": ser(v), "ma6": ser(I["ma6"]), "ma12": ser(I["ma12"]), "ma24": ser(I["ma24"]),
                "vol": [{"time": times[i], "value": int(volg[g][i]), "partial": i > tlast} for i in range(T) if volg[g][i] > 0],
                "band": band, "rs": ser(rsl, 1), "rs_ma": ser(rsma, 1),
                "jeonse": ser(js[g], 1) if g in js else [],
                "pairs": [int(x) for x in pairn[g]],
            },
            "complexes": complexes(ctab, mem_set) if (g in metas or g.startswith("S_")) else [],
        }
        (c_dir / f"{g}.json").write_text(json.dumps(chart, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    rows.sort(key=lambda r: (r["score"] is None, -(r["score"] or 0)))
    order = {"KR": 0, "CAP": 1, "LOC": 2}
    aggs.sort(key=lambda r: (order.get(r["code"], 3), r["name"]))
    prog = st.mf.get("progress") or {}
    cov = {k: (round(v["done"] / v["total"] * 100) if v.get("total") else None) for k, v in prog.items()}
    res = {"market": "re", "date": ym_str(months[tlast]), "partial": ym_str(months[-1]),
           "built": dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "rows": rows, "aggs": aggs,
           "coverage": cov, "last_update": st.mf.get("last_update"), "trades": int(len(tr)),
           "codes_builtin": bool(codes.get("builtin")),
           "counts": {s: sum(1 for r in rows if r["status"] == s) for s in ("상승 추세", "바닥 다지기", "횡보", "하락", "자료 부족")}}
    (out_dir / "results.json").write_text(json.dumps(res, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"  · 지역 {len(rows)}곳 · 상승 추세 {res['counts']['상승 추세']} · 바닥 다지기 {res['counts']['바닥 다지기']} · 하락 {res['counts']['하락']}")
    return res


def has_data(root: Path) -> bool:
    d = Path(root) / "trade"
    return d.exists() and any(d.glob("*.parquet"))


def run(root: Path, out_dir: Path, log=print, progress=None) -> dict:
    key = api_key()
    if key:
        update(root, log, progress, key)
    elif not has_data(root):
        raise RuntimeError("국토부 인증키(MOLIT_API_KEY)가 없습니다. 공공데이터포털에서 발급받아 넣으세요.")
    else:
        log("  · 인증키가 없어 새 자료는 받지 않고, 받아 둔 자료로만 계산합니다.")
    return build(root, out_dir, log)
