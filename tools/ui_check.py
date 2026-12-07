"""배포된 웹앱(GitHub Pages)을 실제 브라우저로 열어 점검합니다(실제 시세·실제 데이터).
GitHub → Actions → check → Run workflow → what: ui 로 실행. 결과는 실행 기록(로그)에 나옵니다.
점검: 처음 화면·시세판·섹터 맵·캘린더·할 일, 두 시장 목록·차트·검색·필터·정렬·설정, 미국 약세 탭(전환·차트·공매도 계획), 휴대폰 화면 전환,
      콘솔 오류·실패한 요청·가로 넘침, 차트 파일이 실제로 열리는지(상위 종목), 처음 열리는 데 걸린 시간."""
import asyncio
import json
import sys
import time

from playwright.async_api import async_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "https://namnyange-prog.github.io/trend-terminal/"
ISSUES, NOTES = [], []

OVERFLOW_JS = """() => {
  const out = [], W = innerWidth;
  const clipped = (e) => { for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) { const s = getComputedStyle(p); if (/(auto|scroll|hidden)/.test(s.overflowX + s.overflow)) return true; } return false; };
  for (const e of document.querySelectorAll('body *')) {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    if (!r.width || !r.height || s.visibility === 'hidden' || s.display === 'none' || s.position === 'fixed') continue;
    if (r.right > W + 1.5 && !clipped(e)) out.push((e.id ? '#' + e.id : e.tagName.toLowerCase() + '.' + String(e.className).split(' ')[0]) + ' r=' + Math.round(r.right));
    if (out.length > 6) break;
  }
  return {sw: document.documentElement.scrollWidth, w: W, out};
}"""


async def run(b, tag, w, h, mobile):
    errs = []
    ctx = await b.new_context(viewport={"width": w, "height": h}, device_scale_factor=2 if mobile else 1,
                              is_mobile=mobile, has_touch=mobile, locale="ko-KR", timezone_id="Asia/Seoul")
    pg = await ctx.new_page()
    pg.on("pageerror", lambda e: errs.append(f"pageerror {e}"))
    pg.on("console", lambda m: errs.append(f"console {m.text[:160]}") if m.type == "error" else None)
    pg.on("requestfailed", lambda r: errs.append(f"요청 실패 {r.url[:110]} {r.failure}") if "ABORTED" not in str(r.failure) else None)
    pg.on("dialog", lambda d: asyncio.ensure_future(d.accept()))

    async def chk(name):
        o = await pg.evaluate(OVERFLOW_JS)
        if o["sw"] > o["w"] + 1 or o["out"]:
            ISSUES.append(f"[{tag}] 가로 넘침 @{name}: {o['sw']}>{o['w']} {o['out']}")
        if errs:
            ISSUES.append(f"[{tag}] 오류 @{name}: " + " | ".join(errs[:4]))
            errs.clear()

    async def click(sel, name, wait=400):
        try:
            el = pg.locator(sel).first
            if not await el.count() or not await el.is_visible():
                ISSUES.append(f"[{tag}] 안 보임: {sel} ({name})")
                return False
            await el.click(timeout=5000)
            await pg.wait_for_timeout(wait)
            await chk(name)
            return True
        except Exception as e:  # noqa: BLE001
            ISSUES.append(f"[{tag}] 클릭 실패 {sel} ({name}): {str(e)[:120]}")
            return False

    t0 = time.time()
    await pg.goto(URL, wait_until="domcontentloaded")
    try:
        await pg.wait_for_function("typeof S !== 'undefined' && S.booted && S.rows && S.rows.length > 0", timeout=30000)
    except Exception:  # noqa: BLE001
        ISSUES.append(f"[{tag}] 30초 안에 목록이 안 뜸")
    NOTES.append(f"[{tag}] 처음 목록까지 {time.time() - t0:.1f}초")
    await pg.wait_for_timeout(6000)
    await chk("처음")
    q = await pg.evaluate("({board: Object.keys(HM.q).length, note: $('#hmQNote').textContent, quotes: Object.keys(QT.data||{}).length, qinfo: ($('#qInfo')||{}).textContent})")
    NOTES.append(f"[{tag}] 시세판·현재가: {q}")
    if q["board"] < 6:
        ISSUES.append(f"[{tag}] 시세판 값이 {q['board']}개뿐: {q['note']}")
    for mk in ("us", "kr"):
        await click(f'#mktSeg button[data-m="{mk}"]', f"시장 {mk}", wait=6000)
        r = await pg.evaluate("""() => ({m: S.market, rows: S.rows.length, date: S.scanDate, tm: document.querySelectorAll('#hmMap .tm').length,
            cal: ($('#calSub')||{}).textContent, ne: S.rows.filter(x => String(x['다음실적발표']||'').length >= 10).length,
            sec: S.rows.filter(x => x['섹터'] && x['섹터'] !== '미분류').length, quotes: Object.keys(QT.data||{}).length,
            lp: [...document.querySelectorAll('#list .lp')].filter(e => e.textContent.trim()).length})""")
        NOTES.append(f"[{tag}] {mk}: {r}")
        if not r["rows"]:
            ISSUES.append(f"[{tag}] {mk} 후보 없음")
        if r["rows"] and r["sec"] < r["rows"] * 0.8:
            ISSUES.append(f"[{tag}] {mk} 섹터 붙은 후보가 적음 {r['sec']}/{r['rows']}")
        if r["rows"] and not r["tm"] and not mobile:
            ISSUES.append(f"[{tag}] {mk} 섹터 맵 비어 있음")
        if r["rows"] and r["ne"] < r["rows"] * 0.3:
            ISSUES.append(f"[{tag}] {mk} 실적 발표일 있는 후보가 적음 {r['ne']}/{r['rows']}")
        if r["rows"] and not r["lp"]:
            ISSUES.append(f"[{tag}] {mk} 목록에 현재가가 안 보임")
        # 상위 종목 차트 파일 점검(브라우저 안에서 같은 경로로)
        bad = await pg.evaluate("""async () => { const out = [];
            for (const x of S.rows.slice(0, 12)) { try { const d = await api(`/api/chart?market=${S.market}&symbol=${encodeURIComponent(x['종목'])}`);
              if (!d || !d.series || !d.series.candles || d.series.candles.length < 100) out.push(x['종목'] + ':짧음'); } catch (e) { out.push(x['종목'] + ':' + e.message.slice(0, 40)); } }
            return out; }""")
        if bad:
            ISSUES.append(f"[{tag}] {mk} 차트 파일 문제: {bad}")
        if mobile:
            await click('#mnav button[data-v="list"]', "목록 탭", wait=500)
        for f in ("buy", "near", "ab", "s12", "all"):
            await click(f'#filters button[data-f="{f}"]', f"필터 {f}", wait=200)
        await click("#list .row", f"{mk} 첫 종목", wait=3500)
        cd = await pg.evaluate("({ok: !!S.chartData, sym: $('#hSym').textContent, price: $('#hPrice').textContent, last: S.chartData && S.chartData.last.date})")
        NOTES.append(f"[{tag}] {mk} 차트: {cd}")
        if not cd["ok"]:
            ISSUES.append(f"[{tag}] {mk} 차트 안 열림")
        # 장중이면 오늘 봉이 트레이딩뷰 지연 시세로 갱신되는지(장 밖이면 건너뜀)
        lv = await pg.evaluate("""async () => { if (!S.chartData || !liveWindow()) return {skip: true};
            for (let i = 0; i < 12 && !(S.chartData.live && S.chartData.live.src === 'tv'); i++) { await liveTick(); await new Promise(r => setTimeout(r, 500)); }
            const L = S.chartData.live, c = S.chartData.series.candles; return {skip: false, ok: !!(L && L.src === 'tv'), live: L, last: c[c.length - 1]}; }""")
        if not lv.get("skip"):
            NOTES.append(f"[{tag}] {mk} 장중 오늘 봉: {lv.get('live')} · 봉 {lv.get('last')}")
            if not lv.get("ok"):
                ISSUES.append(f"[{tag}] {mk} 장중인데 오늘 봉이 갱신되지 않음")
        if mobile:
            await click('#mnav button[data-v="panel"]', "분석 탭", wait=600)
            await click('#mnav button[data-v="home"]', "홈 탭", wait=600)
        else:
            await click("#rlHome", "홈", wait=600)
    # 미국 약세(공매도·풋 후보): 전환 버튼 → 주황 테마·목록·차트 파일·공매도 계획 → 강세로 복귀
    await click('#mktSeg button[data-m="us"]', "시장 us(약세 전)", wait=3000)
    if mobile:
        await click('#mnav button[data-v="list"]', "목록 탭(약세)", wait=500)
    if await click('#sideSeg button[data-s="ub"]', "약세 전환", wait=6000):
        r = await pg.evaluate("""() => ({m: S.market, bear: document.documentElement.classList.contains('bear'), rows: S.rows.length, date: S.scanDate,
            st: [...new Set(S.rows.map(x => stLabel(x['상태'])))], side: [...new Set(S.rows.map(x => x._side))],
            lp: [...document.querySelectorAll('#list .lp')].filter(e => e.textContent.trim()).length})""")
        NOTES.append(f"[{tag}] 약세: {r}")
        if r["m"] != "ub" or not r["bear"]:
            ISSUES.append(f"[{tag}] 약세 전환 안 됨: {r}")
        if not r["rows"]:
            ISSUES.append(f"[{tag}] 약세 후보 없음")
        elif r["side"] != ["bear"]:
            ISSUES.append(f"[{tag}] 약세 목록에 강세 줄이 섞임: {r['side']}")
        bad = await pg.evaluate("""async () => { const out = [];
            for (const x of S.rows.slice(0, 12)) { try { const d = await api(`/api/chart?market=ub&symbol=${encodeURIComponent(x['종목'])}`);
              if (!d || !d.series || d.series.candles.length < 100 || d.side !== 'bear') out.push(x['종목'] + ':이상'); } catch (e) { out.push(x['종목'] + ':' + e.message.slice(0, 40)); } }
            return out; }""")
        if bad:
            ISSUES.append(f"[{tag}] 약세 차트 파일 문제: {bad}")
        for f in ("buy", "near", "ab", "all"):
            await click(f'#filters button[data-f="{f}"]', f"약세 필터 {f}", wait=200)
        if r["rows"]:
            await click("#list .row", "약세 첫 종목", wait=3500)
            if mobile:
                await click('#mnav button[data-v="panel"]', "약세 분석 탭", wait=600)
            p = await pg.evaluate("({ok: !!S.chartData, side: S.chartData && S.chartData.side, plan: $('#right').innerText.includes('공매도 계획'), tmpl: $('#right').innerText.includes('하락 추세 템플릿')})")
            NOTES.append(f"[{tag}] 약세 차트·분석: {p}")
            if not (p["ok"] and p["side"] == "bear" and p["plan"] and p["tmpl"]):
                ISSUES.append(f"[{tag}] 약세 차트·분석 이상: {p}")
        if mobile:
            await click('#mnav button[data-v="list"]', "목록 탭(강세 복귀)", wait=500)
        await click('#sideSeg button[data-s="us"]', "강세 복귀", wait=5000)
        back = await pg.evaluate("({m: S.market, bear: document.documentElement.classList.contains('bear'), rows: S.rows.length})")
        if back["m"] != "us" or back["bear"] or not back["rows"]:
            ISSUES.append(f"[{tag}] 강세 복귀 이상: {back}")
        if mobile:
            await click('#mnav button[data-v="home"]', "홈 탭(약세 점검 뒤)", wait=500)
        else:
            await click("#rlHome", "홈(약세 점검 뒤)", wait=600)
    # 검색: 결과가 나오는지 + 목록이 다른 요소에 가려지지 않는지(휴대폰은 화면 탭마다)
    word = await pg.evaluate("(S.rows[0] || {})['종목'] || 'A'")
    for v in (["home", "list", "chart", "panel"] if mobile else ["home"]):
        try:
            if mobile:
                await pg.locator(f'#mnav button[data-v="{v}"]').click(timeout=5000)
                await pg.wait_for_timeout(400)
                await pg.locator("#mSearchBtn").click(timeout=5000)
                await pg.wait_for_timeout(300)
            await pg.locator("#q").fill(str(word))
            await pg.wait_for_timeout(1200)
            r = await pg.evaluate("""() => { const s = $('#sugg'); if (s.classList.contains('hidden')) return {shown: false};
                const b = s.getBoundingClientRect(); const pts = [[b.left + 12, b.top + 12], [b.left + b.width / 2, b.top + b.height / 2], [b.right - 12, b.bottom - 8]];
                const cover = pts.map(([x, y]) => document.elementFromPoint(x, y)).filter(e => e && !s.contains(e))
                  .map(e => e.id ? '#' + e.id : e.tagName.toLowerCase() + '.' + String(e.className).split(' ')[0]);
                return {shown: true, n: s.children.length, cover}; }""")
            if not r.get("shown"):
                ISSUES.append(f"[{tag}] 검색 결과가 안 나옴({v}, '{word}')")
            elif r["cover"]:
                ISSUES.append(f"[{tag}] 검색 목록이 다른 요소에 가려짐({v}): {r['cover']}")
            await pg.keyboard.press("Escape")
            await pg.mouse.click(5, h - 120)
            await pg.wait_for_timeout(300)
            await chk(f"검색 {v}")
        except Exception as e:  # noqa: BLE001
            ISSUES.append(f"[{tag}] 검색 점검 실패({v}): {str(e)[:120]}")
    if mobile:
        await click('#mnav button[data-v="home"]', "홈 탭(검색 점검 뒤)", wait=500)
    if not mobile:
        await click("#rlSet", "설정", wait=600)
        await click("#mCancel", "설정 닫기", wait=300)
        await click("#rlPhone", "앱 설치·정보", wait=800)
        await click("#cClose", "닫기", wait=300)
    await pg.locator("#todoIn").fill("점검용 할 일")
    await pg.keyboard.press("Enter")
    await pg.wait_for_timeout(300)
    await chk("할 일")
    await ctx.close()


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch()
        await run(b, "PC", 1440, 900, False)
        await run(b, "PC좁음", 1100, 760, False)
        await run(b, "휴대폰", 390, 844, True)
        await b.close()
    print("===== 웹앱 점검 결과 =====")
    print("\n".join(ISSUES) if ISSUES else "문제 없음")
    print("----- 기록 -----")
    print("\n".join(NOTES))


asyncio.run(main())
