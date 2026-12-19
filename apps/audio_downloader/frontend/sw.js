// sw.js — Standalone PWA Service Worker (App Shell only; /api/* passes straight through)
const CACHE_NAME = 'soundvault-shell-v3';
const SHELL_ASSETS = [
    '/',
    '/static/style.css',
    '/static/app.js',
    '/static/player.js',
    '/static/api.js',
    '/static/equalizer.js',
    '/static/media_session.js',
    '/static/icon-192.png',
    '/static/icon-512.png',
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
    );
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
        )
    );
    self.clients.claim();
});

self.addEventListener('fetch', (event) => {
    const url = new URL(event.request.url);
    // Never intercept API calls, Range audio streams, or non-GET requests
    if (event.request.method !== 'GET' || url.pathname.startsWith('/api/')) {
        return;
    }

    event.respondWith(
        fetch(event.request)
            .then((resp) => {
                if (resp.ok && url.origin === self.location.origin) {
                    const copy = resp.clone();
                    caches.open(CACHE_NAME).then((c) => c.put(event.request, copy)).catch(() => {});
                }
                return resp;
            })
            .catch(() => caches.match(event.request))
    );
});
