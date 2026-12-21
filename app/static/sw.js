/* Minimal service worker: caches static files (CSS, JS, icons) so the window opens quickly.
   Pages and API calls are never cached: since the login lock, nothing with your figures is kept
   in the browser's cache, and a locked app shows only the lock screen. */
const CACHE = "shell-v30";
const SHELL = [
  "/static/css/app.css",
  "/static/js/app.js",
  "/static/js/tax.js",
  "/static/js/performance.js",
  "/static/js/spending.js",
  "/static/js/accounts.js",
  "/static/js/import-wizard.js",
  "/static/js/pills.js",
  "/static/js/pickers.js",
  "/static/js/setup.js",
  "/static/js/tour.js",
  "/static/vendor/alpine.min.js",
  "/static/vendor/htmx.min.js",
  "/static/icons/icon.svg",
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  // Drops older caches, including the cached dashboard page from before the lock.
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

const OFFLINE = `<!doctype html><meta charset="utf-8"><meta name="color-scheme" content="dark light"><title>Coldbook</title>
<body style="font:15px -apple-system,system-ui,sans-serif;display:grid;place-items:center;min-height:90vh;margin:0;background:#0a0a0c;color:#a1a1aa">
<div style="text-align:center"><div style="font-size:18px;color:#f4f4f5;font-weight:600">The Coldbook server isn't running</div>
<p>Open the app from its Dock icon or Start menu shortcut to start it.</p></div>`;

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (e.request.mode === "navigate") {
    e.respondWith(fetch(e.request).catch(() => new Response(OFFLINE, { headers: { "Content-Type": "text/html; charset=utf-8" } })));
    return;
  }
  if (!url.pathname.startsWith("/static/")) return; // API and pages: network only
  // Stale-while-revalidate for static assets.
  e.respondWith(
    caches.open(CACHE).then(async (cache) => {
      const cached = await cache.match(e.request);
      const network = fetch(e.request).then((r) => { if (r.ok) cache.put(e.request, r.clone()); return r; }).catch(() => cached);
      return cached || network;
    })
  );
});
