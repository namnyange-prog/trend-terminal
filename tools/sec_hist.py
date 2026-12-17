# -*- coding: utf-8 -*-
"""백테스트용 미국 분기 실적 이력(SEC XBRL companyfacts).

분기(3개월) 매출·영업이익·순이익을 만들고, 각 분기는 '처음 공시된 날'(가장 이른 filed)을 사용 가능일로 씁니다.
다음 해 10-Q에 비교용으로 다시 실린 값 때문에 날짜가 늦춰지지 않게 하려는 것입니다. 4분기 = 연간(10-K) − 9개월 누적.
연락처는 환경변수 SEC_USER_AGENT에서만 읽습니다(primary_data). 결과 형식은 dart_hist.load와 같습니다.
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

TAGS = {
    "rev": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet", "TotalRevenuesAndOtherIncome"],
    "op": ["OperatingIncomeLoss"],
    "ni": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"],
}


def _say(m):
    print(m, flush=True)


def _first_filed(facts: dict, tags: list) -> dict:
    """(start, end) → (처음 공시 값, 처음 공시일). 여러 태그는 같은 기간이면 더 이른 공시를 씀."""
    out = {}
    node = (facts.get("facts") or {}).get("us-gaap") or {}
    for tag in tags:
        t = node.get(tag)
        if not t:
            continue
        for unit, arr in (t.get("units") or {}).items():
            if "/" in unit:
                continue
            for e in arr:
                if not e.get("start") or not e.get("filed"):
                    continue
                try:
                    s, en, v, f = pdx._d(e["start"]), pdx._d(e["end"]), float(e["val"]), e["filed"]
                except Exception:  # noqa: BLE001
                    continue
                k = (s, en)
                if k not in out or f < out[k][1]:
                    out[k] = (v, f)
    return out


def _qkey(end: dt.date) -> tuple:
    d = end - dt.timedelta(days=10)            # 52·53주 회계연도(1월 초 마감 등)를 같은 분기로
    return d.year, (d.month - 1) // 3 + 1


def _quarters(dur: dict) -> dict:
    """{(연, 분기): (3개월 값, 사용 가능일)}"""
    q, fy, m9 = {}, [], {}
    for (s, e), (v, f) in dur.items():
        n = (e - s).days
        if 75 <= n <= 105:
            k = _qkey(e)
            if k not in q or f < q[k][1]:
                q[k] = (v, f)
        elif 340 <= n <= 390:
            fy.append((s, e, v, f))
        elif 250 <= n <= 290:
            m9[(s, e)] = v
    for s, e, v, f in fy:
        k = _qkey(e)
        if k in q:
            continue
        hit = [(me, mv) for (ms, me), mv in m9.items() if abs((ms - s).days) <= 5 and 80 <= (e - me).days <= 105]
        if hit:
            me, mv = max(hit, key=lambda x: x[0])
            q[k] = (v - mv, f)
        else:
            parts = [q.get(_qkey(e - dt.timedelta(days=91 * i))) for i in (1, 2, 3)]
            if all(parts):
                q[k] = (v - sum(p[0] for p in parts), f)
    return q


def _one(args):
    tic, cik, cache = args
    fn = cache / f"{cik}.json"
    if fn.exists() and time.time() - fn.stat().st_mtime < 20 * 3600:
        try:
            return tic, json.loads(fn.read_text())
        except ValueError:
            pass
    for att in range(3):
        try:
            facts = json.loads(pdx._sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"))
            break
        except PermissionError:
            raise
        except FileNotFoundError:
            facts = None
            break
        except Exception:  # noqa: BLE001
            time.sleep(2 + 3 * att)
            facts = None
    recs = []
    if facts:
        qs = {k: _quarters(_first_filed(facts, tags)) for k, tags in TAGS.items()}
        keys = sorted(set().union(*[set(v) for v in qs.values()]))
        for (y, qq) in keys:
            vals, dates = [], []
            for k in ("rev", "op", "ni"):
                x = qs[k].get((y, qq))
                vals.append(None if x is None else x[0])
                if x:
                    dates.append(x[1])
            if dates:
                recs.append([min(dates).replace("-", ""), y, qq, *vals])
    fn.write_text(json.dumps(recs))
    return tic, recs


def load(cache: Path, tickers: list, show_check: bool = True) -> dict:
    """{티커: [(공시일 'YYYYMMDD', 연, 분기, 매출, 영업이익, 순이익), ...]}"""
    if not pdx.sec_ua():
        _say("SEC 연락처(SEC_USER_AGENT) 없음 → 실적 필터를 쓸 수 없음")
        return {}
    cmap = pdx.sec_cik_map(cache)
    want = [(t, cmap.get(t.upper().replace(".", "-"))) for t in tickers]
    want = [(t, c) for t, c in want if c]
    _say(f"실적 이력(SEC): 대상 {len(tickers):,}개 중 CIK 있는 종목 {len(want):,}개")
    d = Path(cache) / "sec_bt"
    d.mkdir(parents=True, exist_ok=True)
    from concurrent.futures import ThreadPoolExecutor
    out, t0 = {}, time.time()
    with ThreadPoolExecutor(max_workers=6) as ex:           # SEC 한도(초당 10회) 안쪽
        for i, (tic, recs) in enumerate(ex.map(_one, [(t, int(c), d) for t, c in want])):
            out[tic] = [tuple(r) for r in recs]
            if (i + 1) % 300 == 0:
                _say(f"  {i + 1:,}/{len(want):,} ({time.time() - t0:.0f}초)")
    _say(f"실적 이력 받기 끝 ({time.time() - t0:.0f}초) · 자료 있는 종목 {sum(1 for v in out.values() if v):,}개")
    a = out.get("AAPL") if show_check else None
    if a:
        _say("확인 애플 분기 매출(억 달러): " + ", ".join(f"{r[1]}Q{r[2]} {r[3] / 1e8:.0f}({r[0]})" for r in a if r[1] >= 2024 and r[3]))
    return out
