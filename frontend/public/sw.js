const SHELL_CACHE = "fieldops-shell-v1";
const ASSET_CACHE = "fieldops-assets-v1";
const SHELL_URLS = ["/", "/favicon.png", "/apple-touch-icon.png", "/pwa-192.png", "/pwa-512.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_URLS)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys
        .filter((key) => key.startsWith("fieldops-") && ![SHELL_CACHE, ASSET_CACHE].includes(key))
        .map((key) => caches.delete(key)),
    )),
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (
    request.method !== "GET" ||
    url.origin !== self.location.origin ||
    url.pathname.startsWith("/__api/") ||
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/auth/")
  ) return;

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).then((response) => response).catch(async () => {
        const shell = await caches.match("/");
        return shell || Response.error();
      }),
    );
    return;
  }

  if (/\.(?:js|css|png|jpe?g|svg|webp|woff2?)$/i.test(url.pathname)) {
    event.respondWith(
      caches.open(ASSET_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const update = fetch(request).then((response) => {
          if (response.ok) void cache.put(request, response.clone());
          return response;
        });
        return cached || update;
      }),
    );
  }
});
