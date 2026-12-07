/* 추세추종 터미널 서비스 워커 — 앱 설치(웹앱)와 PC가 꺼졌을 때 마지막 화면 보기.
   화면 파일·데이터 모두 '네트워크 먼저': PC가 켜져 있으면 항상 최신, 연결이 안 될 때만 저장본을 씁니다. */
const VERSION = "5.2.2";
const SHELL = "tt-shell-" + VERSION;
const DATA = "tt-data-v1";
const SHELL_FILES = ["/", "/manifest.webmanifest", "/static/lightweight-charts.standalone.production.js?v=4.0",
  "/static/qrcode.js?v=4.0", "/static/fonts/GowunBatang-Regular.woff2", "/static/fonts/GowunBatang-Bold.woff2", "/static/icons/icon-192.png", "/static/icons/logo.svg"];
const CACHE_API = /^\/api\/(state|results|chart|positions|fund)$/;
const MAX_DATA = 80;

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(SHELL_FILES)).catch(() => null).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((ks) => Promise.all(ks.filter((k) => k.startsWith("tt-shell-") && k !== SHELL).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

function shellKey(req) {
  return req.mode === "navigate" ? "/" : req;
}

async function trim() {
  const c = await caches.open(DATA);
  const keys = await c.keys();
  for (let i = 0; i < keys.length - MAX_DATA; i++) await c.delete(keys[i]);
}

async function apiFirst(req) {
  try {
    const res = await fetch(req);
    if (res.ok) {
      const c = await caches.open(DATA);
      await c.put(req, res.clone());
      trim();
    }
    return res;
  } catch (err) {
    const hit = await caches.match(req, {cacheName: DATA});
    if (hit) {
      const h = new Headers(hit.headers);
      h.set("X-TT-Offline", "1");
      return new Response(await hit.blob(), {status: 200, headers: h});
    }
    return new Response(JSON.stringify({error: "PC(서버)에 연결할 수 없습니다. PC에서 프로그램이 켜져 있는지 확인하세요.", offline: true}),
      {status: 503, headers: {"Content-Type": "application/json; charset=utf-8"}});
  }
}

async function shellFirst(req) {
  try {
    const res = await fetch(req);
    if (res.ok && res.type === "basic") {
      const copy = res.clone();
      caches.open(SHELL).then((c) => c.put(shellKey(req), copy)).catch(() => null);
    }
    return res;
  } catch (err) {
    const hit = await caches.match(shellKey(req));
    if (hit) return hit;
    if (req.mode === "navigate") {
      const home = await caches.match("/");
      if (home) return home;
    }
    throw err;
  }
}

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) {
    if (CACHE_API.test(url.pathname)) e.respondWith(apiFirst(req));
    return;
  }
  e.respondWith(shellFirst(req));
});

// 피벗 돌파·손절 알림을 누르면 열린 화면으로 돌아가 그 종목을 엽니다(없으면 새로 엶).
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const d = e.notification.data || {};
  const url = new URL("./", self.registration.scope);
  if (d.m) url.searchParams.set("m", d.m);
  if (d.sym) url.searchParams.set("s", d.sym);
  e.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then((cs) => {
    for (const c of cs) {
      if ("focus" in c) { c.postMessage({open: d.sym, m: d.m}); return c.focus(); }
    }
    return self.clients.openWindow ? self.clients.openWindow(url.href) : null;
  }));
});
