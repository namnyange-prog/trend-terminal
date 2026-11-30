#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Actions에서 실행하는 빌드: 한국·미국 스캔 → 휴대폰용 정적 웹앱(site/)을 만듭니다.

  python build_site.py                 # 두 시장 모두
  python build_site.py --markets kr    # 한국만(시험용)

만드는 것
  site/index.html, static/…            화면(PC 앱과 같은 화면, '정적 모드'로 동작)
  site/data/state.json                 기준일·시장 상태·기본 설정
  site/data/{us,kr,crypto}/results.json       스캔 결과(PC 앱의 스캔 결과 목록과 같음)
  site/data/{us,kr,crypto}/c/<종목>.json       후보·관심 종목 차트와 계산 결과(PC 앱의 차트 화면과 같음)
  site/data/{us,kr,crypto}/index.json          검색용 목록
계좌 금액·위험 설정·보유 종목은 휴대폰에만 저장되고, 수량·비중·보유 신호는 휴대폰에서 다시 계산합니다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import trend_screener as ts  # noqa: E402
import trend_app as ta  # noqa: E402

SITE = HERE / "site"


def jdump(path: Path, obj) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(ta.clean(obj), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    path.write_bytes(data)
    return len(data)


def safe_name(sym: str) -> str:
    return re.sub(r"[^0-9A-Za-z.\-^=_]", "_", str(sym))


def load_cfg() -> dict:
    """저장소의 config.json(스캔 설정)과 watchlist.json(관심 종목)."""
    cfg = {}
    try:
        cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    wl = {"us": [], "kr": [], "crypto": []}
    try:
        w = json.loads((HERE / "watchlist.json").read_text(encoding="utf-8"))
        for m in wl:
            wl[m] = [str(x).strip() for x in w.get(m, []) if str(x).strip()]
    except FileNotFoundError:
        pass
    return {"settings": {k: v for k, v in cfg.items() if k in ta.DEFAULTS}, "watchlist": wl}


FACT_KEYS = ("source", "source_url", "industry", "eps_basis", "eps_g", "turnaround", "loss", "eps_accel", "eps_accel3", "eps_hist",
             "rev_g", "rev_accel", "rev_hist", "margin", "margin_yoy", "margin_up", "eps_annual_g", "roe", "last_end",
             "last_filed", "last_report", "next_earn", "stale", "annual_only", "flags", "filings")
ROW_KEYS = ("종목", "종목명", "시장", "상태", "등급", "차트등급", "실적등급", "등급근거", "실적근거", "종합점수", "RS등급",
            "피벗", "피벗대비%", "손절가", "손절폭%", "52주고가대비%", "1개월%", "수축(%)", "베이스(일)", "비고", "시장상태")


def factsheet(app, m: str, rows: list, limit: int = 40) -> dict:
    """매수 범위·피벗 임박·추격 금지 중 차트 등급 C 이상, 종합점수 상위 limit개."""
    pick = [r for r in rows if r.get("상태") in ("매수 범위", "피벗 임박", "추격 금지") and r.get("차트등급") in ("A", "B", "C")]
    pick.sort(key=lambda r: -(r.get("종합점수") or 0))
    items = []
    for r in pick[:limit]:
        hit = app.fund_cache.get((m, r.get("_yf")))
        f = (hit or (None, {}))[1] or {}
        items.append({**{k: r.get(k) for k in ROW_KEYS},
                      "earnings": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in f.items() if k in FACT_KEYS}})
    st = app.scan[m]
    return {"market": m, "date": st.get("date"), "built": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="minutes"),
            "rule": "상태 in (매수 범위, 피벗 임박, 추격 금지) and 차트등급 in (A,B,C), 종합점수 순", "items": items}


def consistency(rows: list, mdir: Path) -> list:
    """스캔 목록과 차트 화면이 같은 숫자를 보여주는지 확인합니다(등급·피벗·손절가·상태)."""
    out = []
    for r in rows:
        fn = mdir / "c" / f"{safe_name(str(r['종목']))}.json"
        if not fn.exists():
            out.append(f"{r['종목']} 차트 없음")
            continue
        try:
            p = json.loads(fn.read_text(encoding="utf-8")).get("plan") or {}
        except (OSError, ValueError):
            out.append(f"{r['종목']} 차트 읽기 실패")
            continue
        for a in ("등급", "상태", "피벗", "손절가", "차트등급"):
            x, y = r.get(a), p.get(a)
            if x is None or y is None:
                continue
            same = (abs(float(x) - float(y)) <= 1e-9 + 1e-6 * abs(float(x))) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else str(x) == str(y)
            if not same:
                out.append(f"{r['종목']} {a} {x}≠{y}")
    return out


def build_re(summary: dict) -> None:
    """부동산: 실거래 받기(실패해도 계속) → 받아 둔 자료로 지수 계산. 받기가 실패해도 지난 자료로 화면을 채웁니다."""
    import realestate as rex
    out = SITE / "data" / "re"
    out.mkdir(parents=True, exist_ok=True)
    root = ta.CACHE / "re"
    ts.console("\n===== 부동산 =====")
    ta.load_keys()
    upd_err = None
    if rex.api_key():
        try:
            rex.update(root, ts.console)
        except Exception as e:  # noqa: BLE001
            upd_err = ta.friendly(e)
            ts.console(f"  ! 실거래 받기 실패: {upd_err}")
    else:
        upd_err = "MOLIT_API_KEY 없음"
        ts.console("  · 국토부 인증키(MOLIT_API_KEY)가 없어 새 자료를 받지 않습니다.")
    if not rex.has_data(root):
        jdump(out / "results.json", {"market": "re", "rows": [], "aggs": [], "date": None, "empty": True,
                                     "need_key": not rex.api_key(), "error": upd_err})
        summary["re"] = {"date": None, "count": 0, "error": upd_err}
        return
    try:
        res = rex.build(root, out, ts.console)
        if upd_err and rex.api_key():
            res["stale"] = f"이번 실거래 받기 실패({upd_err}) — 받아 둔 자료로 계산"
            jdump(out / "results.json", res)
        summary["re"] = {"date": res["date"], "count": len(res["rows"]), "coverage": res.get("coverage"),
                         "trades": res.get("trades"), "error": upd_err}
    except Exception as e:  # noqa: BLE001
        err = ta.friendly(e)
        ts._FLOG.exception("부동산 계산 실패")
        ts.console(f"  ! 부동산 계산 실패: {err}")
        jdump(out / "results.json", {"market": "re", "rows": [], "aggs": [], "date": None, "empty": True, "error": err})
        summary["re"] = {"date": None, "count": 0, "error": err}


def build(markets: list, with_re: bool = False) -> int:
    t0 = time.time()
    for d in (ta.DATA, ta.OUT, ta.CACHE, ta.LOGS):
        d.mkdir(parents=True, exist_ok=True)
    ts._RT["yf_cache"] = str(ta.CACHE / "yfinance")
    ts.setup_runtime(ta.LOGS, redirect=False)
    conf = load_cfg()
    app = ta.App()
    ta.APP = app
    if conf["settings"]:
        app.save_settings(conf["settings"])
    if SITE.exists():
        shutil.rmtree(SITE)
    (SITE / "data").mkdir(parents=True)
    summary = {}
    threading.current_thread().name = "scan-build"   # 스캔 기록 수집 대상
    for m in markets:
        name = ta.MARKET_NAME[m]
        ts.console(f"\n===== {name} 스캔 =====")
        app.scan_busy.acquire()
        app.scanning = m
        app.scan[m].update(running=True, log=[], error=None, started=time.time(), finished=None)
        app._scan_job(m)
        S = app.scan[m]
        res = app.results(m)
        res["fx"] = app.fx_rate() if m in ta.USD_MARKETS else 1.0
        res["exposure_cap"] = (S.get("result") or {}).get("exposure_cap")
        log_lines = [x for x in S["log"] if not x.startswith(" 순위") and "    " not in x[:6]]
        cover = next((x for x in reversed(S["log"]) if "시세 확보" in x), "")
        res["scan_log"] = log_lines[-60:]
        res["coverage"] = cover.strip(" ·")
        res["error"] = S.get("error")
        last_good = ta.CACHE / "last_site" / m          # 지난번 성공한 결과(캐시와 함께 보관)
        if S.get("error") and (last_good / "results.json").exists():
            # 스캔이 실패하면 빈 화면 대신 지난 결과를 그대로 싣고, 실패했다는 표시만 붙입니다.
            ts.console(f"  ! {name} 스캔 실패: {S['error']} → 지난 결과를 유지합니다")
            shutil.copytree(last_good, SITE / "data" / m, dirs_exist_ok=True)
            old = json.loads((SITE / "data" / m / "results.json").read_text(encoding="utf-8"))
            old["stale"] = f"이번 스캔 실패({S['error']}) — 지난 결과({old.get('date') or '?'}) 표시 중"
            jdump(SITE / "data" / m / "results.json", old)
            summary[m] = {"date": old.get("date"), "count": len(old.get("rows") or []), "charts": None, "chart_mb": None,
                          "coverage": old.get("coverage"), "error": S.get("error"), "stale": old["stale"], "chart_fail": []}
            continue
        jdump(SITE / "data" / m / "results.json", res)
        if S.get("error"):
            ts.console(f"  ! {name} 스캔 실패: {S['error']}")
        # 차트: 스캔 후보 전부 + 관심 종목
        syms = [str(r["종목"]) for r in res["rows"]] + conf["watchlist"][m]
        syms = list(dict.fromkeys(syms))
        index, nbytes, fails = [], 0, []
        for i, sym in enumerate(syms, 1):
            try:
                d = app.build_chart(m, sym)
                key = (m, d["meta"]["yf"])
                f = app.fund_cache.get(key)
                d["fund"] = None if not f else ts.fund_view(f[1], ta.cfg_for(m, app.settings))
                d["holding"] = None
                fn = safe_name(d["meta"]["sym"])
                nbytes += jdump(SITE / "data" / m / "c" / f"{fn}.json", d)
                index.append({"sym": d["meta"]["sym"], "name": d["meta"].get("name"), "mkt": d["meta"].get("mkt"), "f": fn})
            except Exception as e:  # noqa: BLE001
                fails.append(f"{sym}: {ta.friendly(e)}")
            if i % 50 == 0:
                ts.console(f"  차트 {i}/{len(syms)}")
        jdump(SITE / "data" / m / "index.json", index)
        # 사실 정리표: 공시 원본에서 받은 숫자와 날짜만 담습니다(점검·기록용).
        facts = factsheet(app, m, res["rows"])
        jdump(SITE / "data" / m / "factsheet.json", facts)
        ts.console(f"  사실 정리표: {len(facts['items'])}개 종목")
        summary[m] = {"date": S.get("date"), "count": len(res["rows"]), "charts": len(index), "chart_mb": round(nbytes / 1e6, 1),
                      "coverage": res["coverage"], "error": S.get("error"), "chart_fail": fails[:20]}
        ts.console(f"  {name}: 후보 {len(res['rows'])}개, 차트 {len(index)}개({nbytes / 1e6:.1f}MB), {res['coverage']}")
        if fails:
            ts.console(f"  차트 실패 {len(fails)}개: {'; '.join(fails[:5])}")
        mism = consistency(res["rows"], SITE / "data" / m)
        summary[m]["mismatch"] = mism[:20]
        ts.console(f"  스캔·차트 일치 점검: {'이상 없음' if not mism else str(len(mism)) + '개 불일치 — ' + '; '.join(mism[:5])}")
        if not S.get("error") and res["rows"] is not None:
            try:
                if last_good.exists():
                    shutil.rmtree(last_good)
                shutil.copytree(SITE / "data" / m, last_good)
            except OSError as e:
                ts.console(f"  (지난 결과 보관 실패: {e})")
    if with_re:
        build_re(summary)
    state = app.state(False)
    state.update(static=True, built=dt.datetime.now(ta.KST).strftime("%Y-%m-%d %H:%M"), summary=summary,
                 repo=os.environ.get("GITHUB_REPOSITORY", ""))
    jdump(SITE / "data" / "state.json", state)
    make_shell(state)
    ts.console(f"\n완료: {time.time() - t0:.0f}초 · {json.dumps(summary, ensure_ascii=False)}")
    ts.flush_console()
    bad = [m for m in markets if summary.get(m, {}).get("error")]
    return 1 if markets and len(bad) == len(markets) else 0


def make_shell(state: dict) -> None:
    """화면 파일을 하위 경로(…github.io/저장소/)에서 동작하도록 상대 경로로 바꿔 복사합니다."""
    st = ta.STATIC
    shutil.copytree(st, SITE / "static", ignore=shutil.ignore_patterns("index.html", "sw.js", "manifest.webmanifest"))
    html = (st / "index.html").read_text(encoding="utf-8")
    repo = state.get("repo") or ""
    conf = {"repo": repo, "built": state.get("built"),
            "actions": f"https://github.com/{repo}/actions/workflows/scan.yml" if repo else "",
            "config": f"https://github.com/{repo}/blob/main/config.json" if repo else "",
            "watchlist": f"https://github.com/{repo}/edit/main/watchlist.json" if repo else ""}
    html = html.replace('href="/manifest.webmanifest"', 'href="manifest.webmanifest"')
    html = html.replace('"/static/', '"static/').replace("'/static/", "'static/").replace('url("/static/', 'url("static/')
    html = html.replace('navigator.serviceWorker.register("/sw.js")', 'navigator.serviceWorker.register("sw.js")')
    html = html.replace("<script>\n\"use strict\";", "<script>window.TT_STATIC = " + json.dumps(conf, ensure_ascii=False)
                        + ";</script>\n<script>\n\"use strict\";", 1)
    (SITE / "index.html").write_text(html, encoding="utf-8")
    man = json.loads((st / "manifest.webmanifest").read_text(encoding="utf-8"))
    man.update(id="./", start_url="./?source=pwa", scope="./")
    for ic in man.get("icons", []):
        ic["src"] = ic["src"].lstrip("/")
    for sc in man.get("shortcuts", []):
        sc["url"] = "./" + sc["url"].lstrip("/")
        for ic in sc.get("icons", []):
            ic["src"] = ic["src"].lstrip("/")
    (SITE / "manifest.webmanifest").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    sw = (st / "sw.js").read_text(encoding="utf-8")
    sw = sw.replace('const SHELL_FILES = ["/", "/manifest.webmanifest", "/static/lightweight-charts.standalone.production.js?v=4.0",\n  "/static/qrcode.js?v=4.0", "/static/fonts/PretendardVariable.woff2", "/static/icons/icon-192.png"];',
                    'const SHELL_FILES = ["./", "manifest.webmanifest", "static/lightweight-charts.standalone.production.js?v=4.0",\n  "static/qrcode.js?v=4.0", "static/fonts/PretendardVariable.woff2", "static/icons/icon-192.png",\n  "data/state.json", "data/kr/results.json", "data/us/results.json", "data/crypto/results.json",\n  "data/kr/index.json", "data/us/index.json", "data/crypto/index.json", "data/re/results.json"];')
    sw = sw.replace('const hit = await caches.match(req, {cacheName: DATA});', 'const hit = await caches.match(req);')
    sw = sw.replace('const CACHE_API = /^\\/api\\/(state|results|chart|positions|fund)$/;', 'const CACHE_API = /\\/data\\/.+\\.json$/;')
    sw = sw.replace('return req.mode === "navigate" ? "/" : req;', 'return req.mode === "navigate" ? new URL("./", self.registration.scope).href : req;')
    sw = sw.replace('if (url.pathname.startsWith("/api/")) {\n    if (CACHE_API.test(url.pathname)) e.respondWith(apiFirst(req));\n    return;\n  }',
                    'if (CACHE_API.test(url.pathname)) { e.respondWith(apiFirst(req)); return; }')
    sw = sw.replace('const home = await caches.match("/");', 'const home = await caches.match(new URL("./", self.registration.scope).href);')
    sw = sw.replace('const VERSION = "4.0.0";', f'const VERSION = "4.0.0-{state.get("built", "").replace(" ", "T")}";')
    for need in ('"./", "manifest.webmanifest"', "CACHE_API = /\\/data\\/", "registration.scope", "caches.match(req);"):
        assert need in sw, f"sw.js 변환 실패: {need}"
    (SITE / "sw.js").write_text(sw, encoding="utf-8")
    (SITE / ".nojekyll").write_text("")
    (SITE / "data" / "build_log.txt").write_text(
        "\n".join(f"[{m}] {json.dumps(v, ensure_ascii=False)}" for m, v in (state.get("summary") or {}).items()), encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="kr,us,crypto,re")
    a = ap.parse_args()
    ms = a.markets.split(",")
    sys.exit(build([m for m in ms if m in ta.MARKETS], with_re="re" in ms))
