// Service Worker des Netz-Monitors.
// Die Version wird beim Veröffentlichen automatisch gesetzt (build.mjs). Nicht von Hand ändern.
const VERSION = '2026-12-04.164011';
const CACHE = 'netz-monitor-' + VERSION;
const CORE = ['./', 'index.html', 'manifest.webmanifest', 'icons/icon-192.png', 'icons/icon-512.png', 'icons/apple-touch-icon.png'];
const NET_TIMEOUT = 4000;

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(CORE.map((u) => new Request(u, { cache: 'reload' })))).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith('netz-monitor-') && k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  const url = new URL(req.url);
  // Fremde Server (Messungen, Schriften), Messdateien und die Versionsabfrage gehen immer direkt ins Netz.
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;
  if (url.pathname.includes('/nm/') || url.pathname.endsWith('/version.json') || url.pathname.startsWith('/api/')) return;

  // Netz zuerst, damit Updates sofort ankommen. Ohne Netz (oder nach 4 s) die gespeicherte Fassung.
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const network = fetch(req, { cache: 'no-cache' }).then((res) => {
      if (res.ok) cache.put(req, res.clone());
      return res;
    });
    const fallback = async () => (await cache.match(req, { ignoreSearch: true })) || (req.mode === 'navigate' ? cache.match('index.html') : undefined);
    try {
      return await Promise.race([
        network,
        new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), NET_TIMEOUT)),
      ]);
    } catch {
      const cached = await fallback();
      if (cached) { e.waitUntil(network.catch(() => {})); return cached; }
      return network;
    }
  })());
});
