/* ==========================================================================
   Krafen — Service Worker (PWA Shell Caching, Offline Fallback & Web Push)
   ========================================================================== */

const CACHE_VERSION = 'krafen-v19';
const LAZY_ASSETS = [
    '/home-builder.js?v=19',
    '/dashboard.css?v=19.2',
    '/studio.js?v=19',
    '/fonts/alice-cyrillic-400-normal.woff2',
    '/fonts/alice-latin-400-normal.woff2',
    '/fonts/cormorant-infant-cyrillic-400-italic.woff2',
    '/fonts/cormorant-infant-cyrillic-400-normal.woff2',
    '/fonts/cormorant-infant-cyrillic-500-normal.woff2',
    '/fonts/cormorant-infant-latin-400-italic.woff2',
    '/fonts/cormorant-infant-latin-400-normal.woff2',
    '/fonts/cormorant-infant-latin-500-normal.woff2',
    '/fonts/jetbrains-mono-cyrillic-wght-normal.woff2',
    '/fonts/jetbrains-mono-latin-wght-normal.woff2',
    '/fonts/manrope-cyrillic-wght-normal.woff2',
    '/fonts/manrope-latin-wght-normal.woff2',
    '/watchlist.js?v=19',
    '/gamelist.js?v=19',
    '/wishlist.js?v=19',
    '/setup.js?v=19',
];
const PRECACHE_ASSETS = [
    '/',
    '/fonts.css?v=19.1',
    '/style.css?v=19',
    '/home.css?v=19',
    '/app.js?v=19',
    '/cmdk.js?v=19',
    '/favicon.png',
    '/icon-192.png',
    '/icon-512.png',
    '/manifest.webmanifest',
    '/danonsha/theme.css',
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE_VERSION).then(async (cache) => {
            await Promise.allSettled(
                PRECACHE_ASSETS.map(async (assetUrl) => {
                    const res = await fetch(assetUrl, { cache: 'reload' });
                    if (res && res.ok) {
                        await cache.put(assetUrl, res);
                    }
                })
            );
        }).then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((keys) => {
            return Promise.all(
                keys.filter((key) => /^krafen-v\d+$/.test(key) && key !== CACHE_VERSION).map((key) => caches.delete(key))
            );
        }).then(() => self.clients.claim())
    );
});

const offline = () => new Response('Нет соединения', {
    status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' },
});

self.addEventListener('fetch', event => {
    const { request } = event;
    const url = new URL(request.url);
    if (request.method !== 'GET' || url.origin !== self.location.origin) return;
    const navigation = request.mode === 'navigate';
    const key = url.pathname + url.search;
    const page = /^\/(?:danonsha\/)?(?:index|gamelist|wishlist|watchlist|setup|wrapped|danonsha)?(?:\.html)?$/;
    const wrapped = /^\/wrapped(?:\.html)?$/.test(url.pathname)
        && [...url.searchParams].every(([name, value]) =>
            (name === 'year' && /^(all|\d{4})$/.test(value)) ||
            (name === 'profile' && ['krafen', 'danonsha'].includes(value)));
    if (navigation) {
        if (!page.test(url.pathname) || (url.search && !wrapped)) return;
    } else if (!PRECACHE_ASSETS.includes(key) && !LAZY_ASSETS.includes(key)) return;

    const cacheKey = navigation && wrapped ? '/wrapped' : request;
    const cache = caches.open(CACHE_VERSION);
    const cached = cache.then(c => c.match(cacheKey)).catch(() => undefined);
    const network = navigation ? fetch(request) : cached.then(hit => hit ? null : fetch(request));
    event.waitUntil(network.then(response => {
        if (!response || response.status !== 200 || response.redirected) return;
        const copy = response.clone();
        return cache.then(c => c.put(cacheKey, copy));
    }).catch(() => {}));
    event.respondWith(network.then(async response => response || await cached || offline())
        .catch(async () => (await cached) || offline()));
});

self.addEventListener('push', (event) => {
    let payload = {};
    try {
        payload = event.data ? event.data.json() : {};
    } catch {
        payload = { body: event.data ? event.data.text() : 'Стрим начался!' };
    }
    const title = payload.title || 'Прямой эфир начался!';
    const options = {
        body: payload.body || 'Заходи на трансляцию',
        icon: payload.icon || '/icon-192.png',
        badge: payload.badge || '/favicon.png',
        tag: payload.tag || 'krafen-stream-live',
        renotify: true,
        data: { url: payload.url || '/' },
    };
    event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const targetUrl = (event.notification.data && event.notification.data.url) || '/';
    const absTarget = new URL(targetUrl, self.location.origin).href;
    event.waitUntil(
        clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
            for (const client of windowClients) {
                if (client.url === absTarget && 'focus' in client) {
                    return client.focus();
                }
            }
            if (clients.openWindow) {
                return clients.openWindow(absTarget);
            }
        })
    );
});
