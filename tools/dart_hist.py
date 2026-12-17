# -*- coding: utf-8 -*-
"""백테스트용 한국 분기 실적 이력(DART 다중회사 주요계정, 2015년~).

각 보고서(1분기·반기·3분기·사업)에서 매출액·영업이익·순이익을 받아 분기(3개월) 값으로 만들고,
공시일(접수번호 앞 8자리)을 함께 저장합니다. 백테스트는 공시일 '다음 날'부터만 그 실적을 씁니다(미래 정보 없음).
인증키는 환경변수 DART_API_KEY에서만 읽고, 기록에 찍지 않습니다.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import primary_data as pdx  # noqa: E402

RC = [("11013", 1), ("11012", 2), ("11014", 3), ("11011", 4)]
NAMES = {"rev": ("매출액", "수익(매출액)", "영업수익", "매출"), "op": ("영업이익",), "ni": ("당기순이익", "분기순이익", "반기순이익")}


def _say(m):
    print(m, flush=True)


def _pick(rows, names):
    for fs in ("CFS", "OFS"):
        for nm in names:
            for r in rows:
                if r.get("fs_div") == fs and r.get("sj_div", "IS") in ("IS", "CIS") and str(r.get("account_nm", "")).replace(" ", "").startswith(nm):
                    return r
        for nm in names:
            for r in rows:
                if r.get("fs_div") == fs and str(r.get("account_nm", "")).replace(" ", "").startswith(nm):
                    return r
    return None


STATS: dict = {}
BATCH = 20


def _call(chunk, year, rc):
    t = time.time()
    try:
        d = pdx._dart_json("fnlttMultiAcnt.json", {"corp_code": ",".join(chunk), "bsns_year": year, "reprt_code": rc})
    except Exception as e:  # noqa: BLE001
        d = {"status": "ERR", "message": type(e).__name__}
    STATS.setdefault("sec", []).append(time.time() - t)
    return d


def _parse(d, rc: str) -> dict:
    out = {}
    by = {}
    for r in d.get("list") or []:
        by.setdefault(r.get("corp_code"), []).append(r)
    for corp, rows in by.items():
        rec = {"d": str(rows[0].get("rcept_no", ""))[:8]}
        for key, names in NAMES.items():
            r = _pick(rows, names)
            if r:
                rec[key] = (pdx._num(r.get("thstrm_amount")), pdx._num(r.get("thstrm_add_amount")),
                            pdx._num(r.get("frmtrm_amount")) if rc != "11011" else None)
        out[corp] = rec
    return out


def _chunk_job(args):
    chunk, year, rc = args
    for att in range(4):
        d = _call(chunk, year, rc)
        st = d.get("status")
        STATS[st] = STATS.get(st, 0) + 1
        if st == "000":
            return _parse(d, rc)
        if st == "013":
            return {}
        if st not in ("020", "ERR"):
            STATS.setdefault("msg", {})[st] = str(d.get("message", ""))[:80]
            return {}
        time.sleep(20 if st == "020" else 3 + 3 * att)
    return {}


def _fetch_report(corps: list, year: int, rc: str) -> dict:
    """{corp: {'d': 공시일, 'rev': (당기 3개월, 당기 누적, 전년 동기 3개월), ...}} — 20개씩 12개 동시 요청."""
    from concurrent.futures import ThreadPoolExecutor
    jobs = [(corps[k:k + BATCH], year, rc) for k in range(0, len(corps), BATCH)]
    out = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for part in ex.map(_chunk_job, jobs):
            out.update(part)
    return out


def load(cache: Path, codes: list, first_year: int = 2015, show_check: bool = True) -> dict:
    """{종목코드: [(공시일 'YYYYMMDD', 연도, 분기, 매출, 영업이익, 순이익), ...]} — 분기 값은 3개월.
    show_check=False: 확인용 종목(삼성전자) 줄을 찍지 않음 — 실거래 계산에서 그 종목이 신호 종목인지 공개 기록에 드러나지 않게."""
    if not pdx.dart_key():
        _say("DART 인증키 없음 → 실적 필터를 쓸 수 없음")
        return {}
    cmap = pdx.dart_corp_map(cache)
    want = sorted({c for c in codes if c in cmap})
    _say(f"실적 이력: 대상 {len(codes):,}개 중 DART 회사코드 있는 종목 {len(want):,}개")
    corps = [cmap[c] for c in want]
    inv = {cmap[c]: c for c in want}
    d = Path(cache) / "dart_bt2"          # 2: 전년 동기 값(frmtrm)까지 저장
    d.mkdir(parents=True, exist_ok=True)
    today = dt.date.today()
    raw = {}
    t0 = time.time()
    for y in range(first_year, today.year + 1):
        for rc, q in RC:
            fn = d / f"{y}_{rc}.json"
            rep = {"_asked": [], "data": {}}
            if fn.exists():
                try:
                    rep = json.loads(fn.read_text(encoding="utf-8"))
                except ValueError:
                    pass
                if y >= today.year - 1 and time.time() - fn.stat().st_mtime > 20 * 3600:
                    rep["_asked"] = []                   # 올해·작년은 하루 지나면 새로(새 공시 반영)
            miss = sorted(set(corps) - set(rep.get("_asked", [])))
            if miss:
                t1 = time.time()
                got = _fetch_report(miss, y, rc)
                rep["data"].update(got)
                rep["_asked"] = sorted(set(rep.get("_asked", [])) | set(miss))
                fn.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
                _say(f"  {y} {rc}: {len(got):,}/{len(miss):,}개 회사 · {time.time() - t1:.0f}초 · 상태 {({k: v for k, v in STATS.items() if k not in ('sec', 'msg')})} {STATS.get('msg', '')}")
                if time.time() - t0 > 3600:
                    _say("실적 이력: 1시간 넘어 중단(받은 만큼만 씀)")
                    break
            raw[(y, q)] = rep["data"]
    _say(f"실적 이력 받기 끝 ({time.time() - t0:.0f}초)")
    out = {}
    for corp, code in inv.items():
        qv, dates = {}, {}
        for (y, q), data in raw.items():
            r = data.get(corp)
            if not r:
                continue
            dates[(y, q)] = r["d"]
            for key in NAMES:
                v = r.get(key)
                if not v:
                    continue
                cur, cum, prevq = v
                if q < 4:
                    qv[(y, q, key)] = cur                                   # 분기·반기 보고서의 당기 = 3개월
                    if cum is not None:
                        qv[(y, q, key, "cum")] = cum
                    if prevq is not None and (y - 1, q, key) not in qv:
                        qv[(y - 1, q, key, "fb")] = prevq                    # 2014년 등 이전 자료 대체
                else:
                    qv[(y, 4, key, "ann")] = cur
        recs = []
        for (y, q), ds in sorted(dates.items()):
            vals = []
            for key in NAMES:
                if q < 4:
                    v = qv.get((y, q, key))
                else:
                    ann = qv.get((y, 4, key, "ann"))
                    c3 = qv.get((y, 3, key, "cum"))
                    if c3 is None and all(qv.get((y, k, key)) is not None for k in (1, 2, 3)):
                        c3 = sum(qv[(y, k, key)] for k in (1, 2, 3))
                    v = None if ann is None or c3 is None else ann - c3
                vals.append(v)
            recs.append((ds, y, q, *vals))
        fb = {(k[0], k[1]): {} for k in qv if len(k) == 4 and k[3] == "fb"}
        for k in qv:
            if len(k) == 4 and k[3] == "fb":
                fb[(k[0], k[1])][k[2]] = qv[k]
        for (y, q), m in fb.items():
            if not any(r[1] == y and r[2] == q for r in recs):
                recs.append(("00000000", y, q, m.get("rev"), m.get("op"), m.get("ni")))   # 비교 기준용(공시일 없음)
        out[code] = sorted(recs, key=lambda r: (r[1], r[2]))
    # 확인용: 삼성전자 분기 영업이익(조 원)
    s = out.get("005930") if show_check else None
    if s:
        _say("확인 삼성전자 분기 영업이익(조원): " + ", ".join(f"{r[1]}Q{r[2]} {r[4] / 1e12:.2f}" for r in s if r[1] >= 2023 and r[4] is not None))
    return out


def probe() -> None:
    """호출 점검: 회사 수별 응답 상태·시간(키는 찍지 않음)."""
    cmap = pdx.dart_corp_map(ROOT / "trend_data" / "cache")
    corps = [cmap[c] for c in ("005930", "000660", "035420", "005380", "051910") if c in cmap]
    allc = sorted(cmap.values())
    for n, cs in (("1", corps[:1]), ("5", corps), ("20", allc[:20]), ("100", allc[:100])):
        for y, rc in ((2024, "11014"), (2016, "11013")):
            t = time.time()
            d = _call(cs, y, rc)
            rows = d.get("list") or []
            _say(f"probe {n}개 {y} {rc}: 상태 {d.get('status')} {str(d.get('message', ''))[:60]} · 행 {len(rows)} · {time.time() - t:.1f}초")
            if rows and n == "1":
                for r in rows[:16]:
                    _say("   " + " | ".join(str(r.get(k, "")) for k in ("fs_div", "sj_div", "account_nm", "thstrm_nm", "thstrm_amount", "thstrm_add_amount", "frmtrm_amount", "rcept_no")))


if __name__ == "__main__":
    if sys.argv[1:2] == ["probe"]:
        probe()
