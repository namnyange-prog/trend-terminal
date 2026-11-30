// 실시간 시세 중계(Cloudflare Workers 무료). 휴대폰 웹앱의 '실시간 시세 중계 주소'에 이 워커 주소를 넣습니다.
// 한국 = 네이버 증권 실시간, 미국 = 야후 파이낸스 정규장 체결가. 브라우저는 이 두 곳을 직접 부를 수 없어서(CORS) 중계가 필요합니다.
// 사용: https://<워커>.workers.dev/?market=kr&syms=005930,000660   →  {"quotes": {"005930": {"price":..,"chg":..,"delay":0}}}
// 개인 용도로만 쓰세요. 아래 ALLOW 에 자기 웹앱 주소만 남기면 다른 사이트에서 못 씁니다.
const ALLOW = ["https://namnyange-prog.github.io"];
const UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"};
const num = (x) => { const v = parseFloat(String(x ?? "").replace(/,/g, "")); return isFinite(v) ? v : null; };

async function kr(codes) {
  const out = {};
  for (let i = 0; i < codes.length; i += 50) {
    const r = await fetch("https://polling.finance.naver.com/api/realtime/domestic/stock/" + codes.slice(i, i + 50).join(","), {headers: UA});
    if (!r.ok) continue;
    for (const d of (await r.json()).datas || []) {
      const p = num(d.closePrice); if (!p) continue;
      let c = num(d.fluctuationsRatio);
      if (c != null && ["4", "5"].includes(String((d.compareToPreviousPrice || {}).code))) c = -Math.abs(c);
      out[d.itemCode] = {price: p, chg: c, time: d.localTradedAt, state: d.marketStatus, delay: 0, src: "네이버"};
    }
  }
  return out;
}

async function us(syms) {
  const out = {};
  for (let i = 0; i < syms.length; i += 20) {
    const part = syms.slice(i, i + 20), yq = part.map((s) => s.replace(/\./g, "-"));
    const r = await fetch(`https://query1.finance.yahoo.com/v7/finance/spark?symbols=${encodeURIComponent(yq.join(","))}&range=1d&interval=1d`, {headers: UA});
    if (!r.ok) continue;
    for (const res of ((await r.json()).spark || {}).result || []) {
      const m = ((res.response || [])[0] || {}).meta || {}, p = m.regularMarketPrice, pc = m.chartPreviousClose || m.previousClose;
      if (!p) continue;
      out[part[yq.indexOf(res.symbol)] || res.symbol] = {price: p, chg: pc ? (p / pc - 1) * 100 : null, delay: 0, src: "야후"};
    }
  }
  return out;
}

export default {
  async fetch(req) {
    const origin = req.headers.get("Origin") || "";
    const cors = {"Access-Control-Allow-Origin": ALLOW.includes(origin) ? origin : ALLOW[0], "Vary": "Origin",
                  "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8"};
    if (req.method === "OPTIONS") return new Response(null, {headers: cors});
    const u = new URL(req.url), m = u.searchParams.get("market");
    const syms = (u.searchParams.get("syms") || "").split(",").map((s) => s.trim()).filter(Boolean).slice(0, 120);
    let quotes = {};
    try {
      quotes = m === "kr" ? await kr(syms.filter((s) => /^\d{6}$/.test(s))) : await us(syms.filter((s) => /^[A-Z0-9.\-]{1,12}$/.test(s)));
    } catch (e) { return new Response(JSON.stringify({error: String(e)}), {status: 502, headers: cors}); }
    return new Response(JSON.stringify({quotes}), {headers: cors});
  },
};
