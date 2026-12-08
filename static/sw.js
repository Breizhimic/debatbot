/* DebatBot — service worker.
   Coquille de l'interface en cache (réseau d'abord, cache en secours) pour que l'app s'ouvre même si le PC
   est injoignable. L'API, le flux SSE et les exports ne passent jamais par le cache : ils sont toujours en direct. */
const CACHE = "debatbot-shell-v1";
const SHELL = [
  "/",
  "/manifest.webmanifest",
  "/static/style.css",
  "/static/render.js",
  "/static/app.js",
  "/static/icons/icon-192.png",
  "/static/icons/apple-touch-icon.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/exports/") || url.pathname.startsWith("/examples/")) return;

  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req.mode === "navigate" ? "/" : req, copy));
        }
        return res;
      })
      .catch(() => caches.match(req.mode === "navigate" ? "/" : req, { ignoreSearch: true }))
  );
});
