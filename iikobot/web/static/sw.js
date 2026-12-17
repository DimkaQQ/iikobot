// Service worker: оболочка приложения работает без сети; данные iiko всегда запрашиваются с сервера
// (последние ответы приложение хранит само и показывает с пометкой «нет связи»).
const VERSION = '__V__';
const SHELL = `shell-${VERSION}`;
const ASSETS = ['/app', '/assets/app.css?v=__V__', '/assets/js/app.js?v=__V__', '/assets/js/core.js', '/assets/js/views.js', '/assets/js/reports.js', '/assets/js/access.js', '/assets/js/saas.js',
  '/assets/vendor/charts.js?v=__V__', '/assets/fonts/onest-cyrillic-wght-normal.woff2', '/assets/fonts/onest-latin-wght-normal.woff2',
  '/assets/icons/icon.svg', '/assets/icons/icon-192.png', '/manifest.webmanifest'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin || url.pathname.startsWith('/api/')) return;
  if (e.request.mode === 'navigate') {
    // сайт для клиентов (/, /site/) не кэшируем; приложение (/app) — сначала сеть, без сети — сохранённая оболочка
    if (!/^\/app\/?$/.test(url.pathname)) return;
    e.respondWith(fetch(e.request).then((r) => { const copy = r.clone(); caches.open(SHELL).then((c) => c.put('/app', copy)); return r; })
      .catch(() => caches.match('/app')));
    return;
  }
  if (url.pathname.startsWith('/site/')) return;
  // шрифты и иконки — из кэша; код и стили — сначала сеть (чтобы обновления приходили сразу), без сети — кэш
  if (/\/(fonts|icons)\//.test(url.pathname)) {
    e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request)));
    return;
  }
  e.respondWith(fetch(e.request).then((r) => { if (r.ok) { const copy = r.clone(); caches.open(SHELL).then((c) => c.put(e.request, copy)); } return r; })
    .catch(() => caches.match(e.request)));
});
