"""원본 공시에서 실적·최근 공시를 받아 실적 등급을 매기는 모듈.

미국: SEC EDGAR (키 없음, 초당 10회 이하, User-Agent에 연락처 필요)
  - https://www.sec.gov/files/company_tickers.json          티커 → CIK
  - https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json  XBRL 재무 수치
  - https://data.sec.gov/submissions/CIK##########.json      최근 공시 목록
한국: DART 오픈API (무료 인증키, 환경변수 DART_API_KEY)
  - corpCode.xml / fnlttSinglAcnt.json / list.json

결과는 trend_screener.fetch_fundamentals와 같은 키(eps_g, eps_accel, turnaround, rev_g, roe, next_earn)에
더 자세한 값(분기별 성장률, 이익률, 연간 성장, 기준일, 공시 목록, 위험 신호)을 더한 dict입니다.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import threading
import time
import zipfile
from pathlib import Path



def sec_ua() -> str | None:
    """SEC 정책: 자동 요청에는 '이름 이메일' 형식의 실제 연락처가 필요합니다(환경변수 SEC_USER_AGENT).
    이메일만 넣어도 되도록 이름은 자동으로 붙입니다."""
    v = (os.environ.get("SEC_USER_AGENT") or "").strip()
    if not v or "@" not in v:
        return None
    return v if " " in v else f"TrendTerminal {v}"
_SEC_LOCK = threading.Lock()
_SEC_LAST = [0.0]
_MEMO: dict = {}
SEC_BLOCK = {"why": None}          # SEC가 거부하면 이번 실행 동안 더 묻지 않음
_MEMO_LOCK = threading.Lock()


# ─────────────────────────────── 공통 ───────────────────────────────
def _get(url: str, headers: dict | None = None, timeout=(10, 40)) -> bytes:
    import trend_screener as ts
    return ts.http_get(url, timeout=timeout, retries=2, headers=headers or {})


def _sec_get(url: str) -> bytes:
    with _SEC_LOCK:                                   # 초당 약 8회로 제한
        wait = 0.125 - (time.time() - _SEC_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _SEC_LAST[0] = time.time()
    ua = sec_ua()
    if not ua:
        raise PermissionError("SEC 연락처(SEC_USER_AGENT)가 설정되지 않음")
    if SEC_BLOCK["why"]:
        raise PermissionError(SEC_BLOCK["why"])
    import requests
    r = requests.get(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}, timeout=(10, 40))
    if r.status_code == 404:
        raise FileNotFoundError(url)
    if r.status_code == 403:
        SEC_BLOCK["why"] = ("SEC가 요청을 거부했습니다(자동 조회 연락처를 인정하지 않음). "
                            "다른 이메일로 SEC_USER_AGENT를 바꿔 보세요")
        raise PermissionError(SEC_BLOCK["why"])
    r.raise_for_status()
    return r.content


def _cached_json(path: Path, max_age_h: float, fetch):
    try:
        if path.exists() and time.time() - path.stat().st_mtime < max_age_h * 3600:
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    data = fetch()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.part")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass
    return data


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s[:10])


def _up(a, b, tol: float = 0.01):
    """a가 b보다 의미 있게 큰가(차이가 tol 이하면 None = 변화 없음)."""
    if a is None or b is None:
        return None
    return True if a - b > tol else False if b - a > tol else None


def _growth(cur, base):
    """전년 동기 대비 성장률. 적자→흑자는 'turn', 적자 지속은 None."""
    if cur is None or base is None:
        return None
    if base > 0:
        return (cur - base) / base
    if base <= 0 < cur:
        return "turn"
    return None


# ─────────────────────────────── SEC (미국) ───────────────────────────────
REV_TAGS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "RevenuesNetOfInterestExpense",
            "SalesRevenueGoodsNet", "SalesRevenueServicesNet", "InterestAndDividendIncomeOperating", "Revenue"]
EPS_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted", "EarningsPerShareBasic",
            "DilutedEarningsLossPerShare", "BasicEarningsLossPerShare"]
NI_TAGS = ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss",
           "ProfitLossAttributableToOwnersOfParent"]
EQ_TAGS = ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
           "EquityAttributableToOwnersOfParent", "Equity"]


def sec_cik_map(cache_dir: Path) -> dict:
    with _MEMO_LOCK:
        if "cik" in _MEMO:
            return _MEMO["cik"]
    raw = _cached_json(Path(cache_dir) / "sec" / "company_tickers.json", 24,
                       lambda: json.loads(_sec_get("https://www.sec.gov/files/company_tickers.json")))
    m = {}
    for v in raw.values():
        t = str(v.get("ticker", "")).upper().replace(".", "-")
        m.setdefault(t, int(v["cik_str"]))
    with _MEMO_LOCK:
        _MEMO["cik"] = m
    return m


def _facts_entries(facts: dict, tags: list, unit_hint: str):
    """여러 태그를 우선순위대로 합쳐 (start, end) → (값, 공시일, 양식) 사전을 만듭니다."""
    dur, inst = {}, {}
    for tax in ("us-gaap", "ifrs-full"):
        node = facts.get(tax) or {}
        for tag in tags:
            t = node.get(tag)
            if not t:
                continue
            units = t.get("units") or {}
            cand = [u for u in units if (u == unit_hint if unit_hint else True)]
            if not cand:
                if unit_hint == "USD/shares":
                    cand = [u for u in units if u.endswith("/shares")]
                elif unit_hint == "USD":
                    cand = [u for u in units if "/" not in u]
            if not cand:
                continue
            unit = max(cand, key=lambda u: len(units[u]))
            for e in units[unit]:
                try:
                    end = _d(e["end"])
                    val = float(e["val"])
                    filed = e.get("filed", "")
                except Exception:  # noqa: BLE001
                    continue
                if e.get("start"):
                    key = (_d(e["start"]), end)
                    tgt = dur
                else:
                    key = end
                    tgt = inst
                old = tgt.get(key)
                if old is None or (old[3] == tag and filed > old[1]):
                    tgt[key] = (val, filed, e.get("form", ""), tag)
    return dur, inst


def _quarters(dur: dict) -> list:
    """3개월 값 목록 [(분기말, 값, 공시일, 추정여부)]. 4분기는 연간 − 9개월 누적으로 계산."""
    q, fy, m9 = {}, [], {}
    for (s, e), (v, filed, form, _tag) in dur.items():
        n = (e - s).days
        if 75 <= n <= 105:
            if e not in q or filed > q[e][1]:
                q[e] = (v, filed, False)
        elif 340 <= n <= 390:
            fy.append((s, e, v, filed))
        elif 250 <= n <= 290:
            m9[(s, e)] = (v, filed)
    for s, e, v, filed in fy:
        if any(abs((qe - e).days) <= 5 for qe in q):
            continue
        hit = [(ms, me, mv) for (ms, me), (mv, _f) in m9.items() if abs((ms - s).days) <= 5 and 80 <= (e - me).days <= 105]
        if hit:
            ms, me, mv = max(hit, key=lambda x: x[1])
            q[e] = (v - mv, filed, True)
    return sorted(((e, v, f, est) for e, (v, f, est) in q.items()), key=lambda x: x[0])


def _annual(dur: dict) -> list:
    out = {}
    for (s, e), (v, filed, form, _t) in dur.items():
        if 340 <= (e - s).days <= 390:
            if e not in out or filed > out[e][1]:
                out[e] = (v, filed)
    return sorted(((e, v) for e, (v, _f) in out.items()), key=lambda x: x[0])


def _yoy_series(qs: list) -> list:
    """각 분기의 전년 동기 대비 성장률 목록 [(분기말, 성장률 또는 'turn' 또는 None)]."""
    by_end = {e: v for e, v, _f, _x in qs}
    out = []
    for e, v, _f, _x in qs:
        base = next((bv for be, bv in by_end.items() if 350 <= (e - be).days <= 380), None)
        out.append((e, _growth(v, base) if base is not None else None, v, base))
    return out


ITEM_NAMES = {"1.01": "중요 계약 체결", "1.02": "중요 계약 해지", "1.03": "파산·회생", "2.01": "인수·매각 완료",
              "2.02": "실적 발표", "2.03": "채무 발생", "2.05": "구조조정 비용", "2.06": "자산 손상",
              "3.01": "상장 유지 기준 미달 통지", "3.02": "비공개 주식 발행", "3.03": "주주 권리 변경",
              "4.01": "감사인 교체", "4.02": "과거 재무제표 신뢰 불가", "5.01": "지배권 변경", "5.02": "임원 변동",
              "5.03": "정관 변경", "5.07": "주총 결과", "7.01": "공정공시(Reg FD)", "8.01": "기타 중요 사항",
              "9.01": "재무제표·첨부"}
SEVERE_ITEMS = {"1.03": "파산·회생 공시", "4.02": "과거 재무제표 신뢰 불가 공시", "3.01": "상장 유지 기준 미달 통지"}
TARGET_FORMS = ("SC 14D9", "SC 14D9/A")                     # 공개매수 대상 회사의 의견서 → 피인수 확실
MERGER_FORMS = ("425", "PREM14A", "DEFM14A", "PREM14C", "DEFM14C", "SC TO-T", "SC TO-T/A", "S-4")
DILUTION_FORMS = ("S-1", "S-3", "424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "F-1", "F-3")


def sec_filings(cik: int, cache_dir: Path, days: int = 45, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    raw = _cached_json(Path(cache_dir) / "sec" / f"sub_{cik}.json", 12,
                       lambda: json.loads(_sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")))
    rec = (raw.get("filings") or {}).get("recent") or {}
    forms = rec.get("form", [])
    out, last_earn = [], None
    flags = []
    for i, form in enumerate(forms):
        try:
            fd = _d(rec["filingDate"][i])
        except Exception:  # noqa: BLE001
            continue
        items = [x.strip() for x in str((rec.get("items") or [""] * len(forms))[i] or "").split(",") if x.strip()]
        if form in ("8-K", "6-K") and "2.02" in items and last_earn is None:
            last_earn = fd
        if (today - fd).days > days:
            continue
        acc = rec["accessionNumber"][i].replace("-", "")
        doc = (rec.get("primaryDocument") or [""] * len(forms))[i]
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}" if doc else \
            f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}"
        what = ", ".join(ITEM_NAMES.get(x, x) for x in items if x != "9.01") if items else ""
        out.append({"date": fd.isoformat(), "form": form, "what": what, "url": url})
        for it in items:
            if it in SEVERE_ITEMS:
                flags.append({"level": "severe", "date": fd.isoformat(), "text": SEVERE_ITEMS[it], "url": url})
        if form.startswith(("NT 10-", "NT 20-")):
            flags.append({"level": "severe", "date": fd.isoformat(), "text": "정기보고서 제출 지연(NT)", "url": url})
        if form in TARGET_FORMS:
            flags.append({"level": "severe", "date": fd.isoformat(), "text": "공개매수 대상(피인수 진행 중)", "url": url})
        elif form in MERGER_FORMS:
            flags.append({"level": "caution", "kind": "merger", "date": fd.isoformat(),
                          "text": f"인수·합병 관련 공시({form}): 피인수 쪽이면 주가가 인수 조건에 묶임", "url": url})
        if form in DILUTION_FORMS or "3.02" in items:
            flags.append({"level": "caution", "date": fd.isoformat(), "text": f"주식 발행·증자 관련 공시({form})", "url": url})
    return {"filings": out[:25], "flags": flags, "last_earn": last_earn.isoformat() if last_earn else None,
            "name": raw.get("name"), "sic": raw.get("sicDescription")}


def sec_fundamentals(ticker: str, cache_dir: Path, today: dt.date | None = None) -> dict:
    """SEC XBRL에서 분기 EPS·매출·순이익을 만들어 성장률을 계산합니다. 자료가 없으면 빈 dict."""
    today = today or dt.date.today()
    cik = sec_cik_map(cache_dir).get(ticker.upper().replace(".", "-"))
    if not cik:
        return {}
    facts = _cached_json(Path(cache_dir) / "sec" / f"facts_{cik}.json", 20,
                         lambda: json.loads(_sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")))
    f = facts.get("facts") or {}
    res = metrics_from_series(
        eps=_facts_entries(f, EPS_TAGS, "USD/shares")[0],
        rev=_facts_entries(f, REV_TAGS, "USD")[0],
        ni=_facts_entries(f, NI_TAGS, "USD")[0],
        eq_inst=_facts_entries(f, EQ_TAGS, "USD")[1], today=today)
    res["source"] = "SEC 공시"
    res["source_url"] = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=10-Q"
    try:
        fl = sec_filings(cik, cache_dir, today=today)
        res.update(filings=fl["filings"], flags=fl["flags"], last_report=fl["last_earn"], industry=fl.get("sic"))
    except Exception as e:  # noqa: BLE001
        res["filings_error"] = str(e)[:120]
    return res


def metrics_from_series(eps: dict, rev: dict, ni: dict, eq_inst: dict, today: dt.date) -> dict:
    eq_q, rv_q, ni_q = _quarters(eps), _quarters(rev), _quarters(ni)
    res = {"eps_g": None, "eps_accel": None, "turnaround": False, "rev_g": None, "roe": None, "next_earn": None}
    # EPS가 없으면 순이익으로 대신(주식 수 변화는 무시)
    base_q = eq_q if len(eq_q) >= 5 else ni_q
    res["eps_basis"] = "EPS" if base_q is eq_q else "순이익"
    ey = _yoy_series(base_q)[-4:]
    ry = _yoy_series(rv_q)[-4:]
    if ey:
        g = [x[1] for x in ey]
        last = g[-1]
        if last == "turn":
            res["turnaround"] = True
        elif last is not None:
            res["eps_g"] = last
        elif ey[-1][2] is not None and ey[-1][2] <= 0:
            res["eps_g"] = -1.0          # 적자 지속
            res["loss"] = True
        num = [x if isinstance(x, float) else None for x in g]
        if len(num) >= 2:
            res["eps_accel"] = _up(num[-1], num[-2], 0.02)
        if len(num) >= 3 and None not in num[-3:]:
            res["eps_accel3"] = bool(_up(num[-1], num[-2], 0.02) and _up(num[-2], num[-3], 0.02))
        res["eps_hist"] = [{"end": e.isoformat(), "g": (None if x is None else "turn" if x == "turn" else round(x, 4)),
                            "v": v, "est": est} for (e, x, v, _b), (_e2, _v2, _f2, est) in zip(ey, base_q[-len(ey):])]
    if ry:
        g = [x[1] if isinstance(x[1], float) else None for x in ry]
        if g[-1] is not None:
            res["rev_g"] = g[-1]
        if len(g) >= 2:
            res["rev_accel"] = _up(g[-1], g[-2], 0.01)
        res["rev_hist"] = [{"end": e.isoformat(), "g": None if x is None or x == "turn" else round(x, 4), "v": v}
                           for e, x, v, _b in ry]
    # 순이익률: 같은 분기의 순이익 ÷ 매출
    rv = {e: v for e, v, _f, _x in rv_q}
    nm = [(e, v / rv[e]) for e, v, _f, _x in ni_q if rv.get(e)]
    if nm:
        e0, m0 = nm[-1]
        prev = next((m for e, m in nm if 350 <= (e0 - e).days <= 380), None)
        res["margin"] = round(m0, 4)
        if prev is not None:
            res["margin_yoy"] = round(prev, 4)
            res["margin_up"] = _up(m0, prev, 0.002)
    # 연간 EPS 성장
    ann = _annual(eps) or _annual(ni)
    if len(ann) >= 2:
        ga = _growth(ann[-1][1], ann[-2][1])
        res["eps_annual_g"] = "turn" if ga == "turn" else (round(ga, 4) if ga is not None else None)
        res["annual_end"] = ann[-1][0].isoformat()
    # ROE: 최근 4분기 순이익 합 ÷ 최근 자본
    if len(ni_q) >= 4 and eq_inst:
        last4 = ni_q[-4:]
        if (last4[-1][0] - last4[0][0]).days <= 300:
            eq_end = max(eq_inst)
            eqv = eq_inst[eq_end][0]
            if eqv > 0:
                res["roe"] = sum(x[1] for x in last4) / eqv
    ends = [x[0] for x in (eq_q[-1:] + rv_q[-1:] + ni_q[-1:])]
    if ends:
        le = max(ends)
        res["last_end"] = le.isoformat()
        res["stale"] = bool((today - le).days > 150)
        filed = [x[2] for x in (eq_q + rv_q) if x[0] == le]
        if filed:
            res["last_filed"] = max(filed)
    res["quarterly"] = bool(rv_q or eq_q)
    if not rv_q and not eq_q and ann:
        res["annual_only"] = True
    return res


# ─────────────────────────────── DART (한국) ───────────────────────────────
DART = "https://opendart.fss.or.kr/api"
REPRT = {"11013": (3, "1분기"), "11012": (6, "반기"), "11014": (9, "3분기"), "11011": (12, "사업")}
DART_SEVERE = ("감사의견", "불성실공시", "관리종목", "상장적격성", "횡령", "배임", "회생절차", "파산", "거래정지")
DART_TARGET = ("의견표명서",)                                        # 공개매수 대상 회사의 의견 표명
DART_MERGER = ("공개매수", "합병결정", "주식교환", "주식이전", "영업양수도", "최대주주변경을수반하는")
DART_DILUTE = ("유상증자결정", "전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")
DART_GOOD = ("단일판매ㆍ공급계약체결", "단일판매·공급계약체결", "영업(잠정)실적", "매출액또는손익구조",
             "자기주식취득결정", "무상증자결정", "신규시설투자")


def dart_key() -> str | None:
    return os.environ.get("DART_API_KEY") or None


def _dart_json(path: str, params: dict) -> dict:
    from urllib.parse import urlencode
    return json.loads(_get(f"{DART}/{path}?{urlencode({'crtfc_key': dart_key(), **params})}"))


def dart_corp_map(cache_dir: Path) -> dict:
    with _MEMO_LOCK:
        if "dart" in _MEMO:
            return _MEMO["dart"]

    def fetch():
        from urllib.parse import urlencode
        z = zipfile.ZipFile(io.BytesIO(_get(f"{DART}/corpCode.xml?{urlencode({'crtfc_key': dart_key()})}")))
        xml = z.read(z.namelist()[0]).decode("utf-8")
        m = {}
        for blk in re.findall(r"<list>(.*?)</list>", xml, re.S):
            sc = re.search(r"<stock_code>\s*(\d{6})\s*</stock_code>", blk)
            cc = re.search(r"<corp_code>(\d+)</corp_code>", blk)
            if sc and cc:
                m[sc.group(1)] = cc.group(1)
        return m
    m = _cached_json(Path(cache_dir) / "dart" / "corp_map.json", 24 * 7, fetch)
    with _MEMO_LOCK:
        _MEMO["dart"] = m
    return m


def _num(x):
    try:
        s = str(x).replace(",", "").strip()
        return float(s) if s not in ("", "-") else None
    except Exception:  # noqa: BLE001
        return None


def _pick(rows: list, names: tuple):
    """연결재무제표(CFS) 우선으로 계정 하나를 고릅니다."""
    for fs in ("CFS", "OFS"):
        for nm in names:
            for r in rows:
                if r.get("fs_div") == fs and r.get("account_nm", "").replace(" ", "") .startswith(nm):
                    return r
    return None


def dart_fundamentals(code: str, cache_dir: Path, today: dt.date | None = None) -> dict:
    """DART 주요계정으로 최근 분기들의 매출·영업이익·순이익 전년 동기 대비 성장률을 계산합니다."""
    today = today or dt.date.today()
    if not dart_key():
        return {}
    corp = dart_corp_map(cache_dir).get(code)
    if not corp:
        return {}
    periods = []                                   # 최근 보고서부터 거꾸로
    for y in (today.year, today.year - 1, today.year - 2):
        for rc in ("11014", "11012", "11013", "11011"):
            periods.append((y, rc))
    periods.sort(key=lambda p: (p[0], REPRT[p[1]][0]), reverse=True)
    got = []
    for y, rc in periods:
        if len(got) >= 4:
            break
        cache = Path(cache_dir) / "dart" / f"fin_{corp}_{y}_{rc}.json"
        try:
            d = _cached_json(cache, 24 if y >= today.year - 1 else 24 * 30,
                             lambda: _dart_json("fnlttSinglAcnt.json", {"corp_code": corp, "bsns_year": y, "reprt_code": rc}))
        except Exception:  # noqa: BLE001
            continue
        if d.get("status") != "000" or not d.get("list"):
            continue
        rows = d["list"]
        q = {}
        for key, names in (("rev", ("매출액", "수익(매출액)", "영업수익")), ("op", ("영업이익",)),
                           ("ni", ("당기순이익", "분기순이익", "반기순이익"))):
            r = _pick(rows, names)
            if not r:
                continue
            if rc == "11011":
                cur, prev = _num(r.get("thstrm_amount")), _num(r.get("frmtrm_amount"))
            else:                                    # 분기·반기 보고서: 3개월 값과 전년 동기 3개월 값
                cur = _num(r.get("thstrm_amount"))
                prev = _num(r.get("frmtrm_q_amount")) if r.get("frmtrm_q_amount") not in (None, "") else _num(r.get("frmtrm_amount"))
            q[key] = (cur, prev)
        rcept = rows[0].get("rcept_no", "")
        got.append({"year": y, "rc": rc, "label": f"{y} {REPRT[rc][1]}", "vals": q, "rcept_no": rcept})
    if not got:
        return {}
    res = {"eps_g": None, "eps_accel": None, "turnaround": False, "rev_g": None, "roe": None, "next_earn": None,
           "source": "DART 공시", "eps_basis": "순이익", "quarterly": True}
    annual_first = got[0]["rc"] == "11011"
    gs = []
    for p in got:
        ni = p["vals"].get("ni") or p["vals"].get("op")
        rv = p["vals"].get("rev")
        gs.append((p, _growth(*ni) if ni else None, _growth(*rv) if rv else None))
    p0, g0, r0 = gs[0]
    if g0 == "turn":
        res["turnaround"] = True
    elif g0 is not None:
        res["eps_g"] = g0
    elif p0["vals"].get("ni") and p0["vals"]["ni"][0] is not None and p0["vals"]["ni"][0] <= 0:
        res["eps_g"], res["loss"] = -1.0, True
    if isinstance(r0, float):
        res["rev_g"] = r0
    num = [g if isinstance(g, float) else None for _p, g, _r in gs]
    if len(num) >= 2:
        res["eps_accel"] = _up(num[0], num[1], 0.02)
    if len(num) >= 3 and None not in num[:3]:
        res["eps_accel3"] = bool(_up(num[0], num[1], 0.02) and _up(num[1], num[2], 0.02))
    rn = [r if isinstance(r, float) else None for _p, _g, r in gs]
    if len(rn) >= 2:
        res["rev_accel"] = _up(rn[0], rn[1], 0.01)
    rv, ni = p0["vals"].get("rev"), p0["vals"].get("ni")
    if rv and ni and rv[0] and rv[1] and ni[0] is not None and ni[1] is not None:
        res["margin"], res["margin_yoy"] = round(ni[0] / rv[0], 4), round(ni[1] / rv[1], 4)
        res["margin_up"] = _up(res["margin"], res["margin_yoy"], 0.002)
    res["eps_hist"] = [{"end": p["label"], "g": None if g is None else "turn" if g == "turn" else round(g, 4)} for p, g, _r in reversed(gs)]
    res["rev_hist"] = [{"end": p["label"], "g": None if not isinstance(r, float) else round(r, 4)} for p, _g, r in reversed(gs)]
    res["last_end"] = p0["label"]
    res["annual_first"] = annual_first
    res["source_url"] = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={p0['rcept_no']}" if p0["rcept_no"] else "https://dart.fss.or.kr"
    try:
        res.update(dart_filings(corp, cache_dir, today=today))
    except Exception as e:  # noqa: BLE001
        res["filings_error"] = str(e)[:120]
    return res


def dart_filings(corp: str, cache_dir: Path, days: int = 45, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    bgn = (today - dt.timedelta(days=days)).strftime("%Y%m%d")
    d = _cached_json(Path(cache_dir) / "dart" / f"list_{corp}_{today:%Y%m%d}.json", 6,
                     lambda: _dart_json("list.json", {"corp_code": corp, "bgn_de": bgn, "end_de": today.strftime("%Y%m%d"),
                                                      "page_count": 100}))
    out, flags = [], []
    for r in d.get("list") or []:
        nm = re.sub(r"\s+", "", r.get("report_nm", ""))
        date = dt.datetime.strptime(r["rcept_dt"], "%Y%m%d").date().isoformat()
        url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={r['rcept_no']}"
        out.append({"date": date, "form": r.get("report_nm", "").strip(), "what": "", "url": url})
        if any(k in nm for k in DART_SEVERE):
            flags.append({"level": "severe", "date": date, "text": r.get("report_nm", "").strip(), "url": url})
        elif any(k in nm for k in DART_TARGET):
            flags.append({"level": "severe", "date": date, "text": "공개매수 대상(피인수 진행 중): " + r.get("report_nm", "").strip(), "url": url})
        elif any(k in nm for k in DART_MERGER):
            flags.append({"level": "caution", "kind": "merger", "date": date,
                          "text": f"인수·합병 관련 공시({r.get('report_nm', '').strip()}): 피인수 쪽이면 주가가 묶임", "url": url})
        elif any(k in nm for k in DART_DILUTE):
            flags.append({"level": "caution", "date": date, "text": r.get("report_nm", "").strip(), "url": url})
    return {"filings": out[:25], "flags": flags}


# ─────────────────────────────── 실적 등급 ───────────────────────────────
def earnings_grade(f: dict, eps_min: float = 25.0, rev_min: float = 20.0):
    """오닐 CAN SLIM의 C·A, 미너비니의 '분기 EPS·매출·이익률 동반 가속'을 점수로.
    반환: (점수 0~100 또는 None, 등급 A~D 또는 None, 근거 목록)"""
    if not f:
        return None, None, ["실적 자료 없음"]
    parts, why = [], []
    eg, rg = f.get("eps_g"), f.get("rev_g")
    basis = f.get("eps_basis") or "EPS"
    if f.get("turnaround"):
        parts.append((25, 30)); why.append(f"분기 {basis} 흑자 전환")
    elif eg is not None:
        if f.get("loss"):
            parts.append((0, 30)); why.append(f"분기 적자 지속")
        else:
            pts = 30 if eg >= eps_min / 100 else 15 if eg >= 0.10 else 5 if eg >= 0 else 0
            parts.append((pts, 30)); why.append(f"분기 {basis} {eg * 100:+.0f}%")
    if f.get("eps_accel") is not None:
        a3 = f.get("eps_accel3")
        parts.append(((10 if f["eps_accel"] else 0) + (5 if a3 else 0), 15))
        why.append("이익 성장 3분기 연속 가속" if a3 else "이익 성장 가속" if f["eps_accel"] else "이익 성장 둔화")
    if rg is not None:
        pts = 20 if rg >= rev_min / 100 else 10 if rg >= 0.10 else 3 if rg >= 0 else 0
        parts.append((pts, 20)); why.append(f"분기 매출 {rg * 100:+.0f}%")
    if f.get("rev_accel") is not None:
        parts.append((5 if f["rev_accel"] else 0, 5)); why.append("매출 가속" if f["rev_accel"] else "매출 둔화")
    if f.get("margin_up") is not None:
        parts.append((10 if f["margin_up"] else 0, 10)); why.append("이익률 개선" if f["margin_up"] else "이익률 하락")
    ag = f.get("eps_annual_g")
    if ag is not None:
        pts = 10 if ag == "turn" or (isinstance(ag, float) and ag >= 0.25) else 5 if isinstance(ag, float) and ag >= 0.10 else 0
        parts.append((pts, 10)); why.append("연간 흑자 전환" if ag == "turn" else f"연간 {basis} {ag * 100:+.0f}%")
    if f.get("roe") is not None:
        r = f["roe"]
        parts.append((10 if r >= 0.17 else 5 if r >= 0.10 else 0, 10)); why.append(f"ROE {r * 100:.0f}%")
    core = (eg is not None or f.get("turnaround")) or rg is not None
    if not parts or not core:
        return None, None, ["실적 자료 없음"]
    if f.get("stale"):
        return None, None, [f"최근 분기 자료가 오래됨({f.get('last_end')}): 등급 매기지 않음"]
    score = 100.0 * sum(a for a, _ in parts) / sum(b for _, b in parts)
    grade = "A" if score >= 70 else "B" if score >= 50 else "C"
    worse = f.get("loss") or (eg is not None and not f.get("turnaround") and eg < 0) or (rg is not None and rg < 0)
    if score < 30 and worse:
        grade = "D"                                  # D는 '나빠지는 중'일 때만(느린 성장은 C)
    if eg is not None and not f.get("turnaround") and eg <= -0.25 and (rg is None or rg < 0):
        grade = "D"; why.append("이익·매출 동반 감소")
    if f.get("stale"):
        why.append(f"최근 분기 자료가 오래됨({f.get('last_end')})")
    return score, grade, why


# ─────────────────────────────── 연결 확인 ───────────────────────────────
def selfcheck() -> list:
    """원본 공시 연결이 실제로 되는지 한 번씩 요청해 보고 결과 문장 목록을 돌려줍니다(키 값은 출력하지 않음)."""
    import requests
    out = []
    v = (os.environ.get("SEC_USER_AGENT") or "").strip()
    if not v:
        out.append("SEC: 연락처(SEC_USER_AGENT) 없음")
    else:
        email = v.split()[-1]
        for ua in dict.fromkeys([sec_ua(), f"Trend Terminal {email}", f"{email.split('@')[0]} {email}"]):
            try:
                r = requests.get("https://data.sec.gov/submissions/CIK0000320193.json",
                                 headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}, timeout=20)
                why = ""
                if r.status_code != 200:
                    m = re.search(r"<title>(.*?)</title>", r.text, re.S | re.I)
                    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", r.text, re.S | re.I)
                    why = " · " + " / ".join(re.sub(r"\s+", " ", x.group(1)).strip()[:90] for x in (m, h1) if x)
                out.append(f"SEC: User-Agent 형식 '{ua.replace(email, '<이메일>')}' → HTTP {r.status_code}{why}")
            except Exception as e:  # noqa: BLE001
                out.append(f"SEC: 연결 실패 {type(e).__name__}")
            time.sleep(0.3)
    if not dart_key():
        out.append("DART: 인증키(DART_API_KEY) 없음")
    else:
        try:
            from urllib.parse import urlencode
            r = requests.get(f"{DART}/list.json?{urlencode({'crtfc_key': dart_key(), 'page_count': 1})}", timeout=20)
            j = r.json()
            out.append(f"DART: 공시검색 → HTTP {r.status_code}, status {j.get('status')} {j.get('message')}")
            r = requests.get(f"{DART}/fnlttSinglAcnt.json?{urlencode({'crtfc_key': dart_key(), 'corp_code': '00126380', 'bsns_year': 2026, 'reprt_code': '11014'})}", timeout=20)
            j = r.json()
            rows = j.get("list") or []
            ex = next((x for x in rows if x.get("account_nm") == "매출액" and x.get("fs_div") == "CFS"), {})
            out.append(f"DART: 삼성전자 2026 3분기 주요계정 → status {j.get('status')} {j.get('message')}, 항목 {len(rows)}개, "
                       f"매출액 필드 {sorted(k for k in ex if 'amount' in k or k.endswith('_nm'))}")
            out.append("DART: 매출액 값 " + f"thstrm={ex.get('thstrm_amount')} add={ex.get('thstrm_add_amount')} "
                       f"frmtrm={ex.get('frmtrm_amount')} frmtrm_q={ex.get('frmtrm_q_amount')} frmtrm_add={ex.get('frmtrm_add_amount')}")
            t0 = time.time()
            r = requests.get(f"{DART}/corpCode.xml?{urlencode({'crtfc_key': dart_key()})}", timeout=60)
            out.append(f"DART: 회사 코드 목록 → HTTP {r.status_code}, {len(r.content) / 1e6:.1f}MB, {time.time() - t0:.1f}초")
        except Exception as e:  # noqa: BLE001
            out.append(f"DART: 연결 실패 {type(e).__name__}: {str(e)[:100]}")
    return out


if __name__ == "__main__":
    for line in selfcheck():
        print(line)
