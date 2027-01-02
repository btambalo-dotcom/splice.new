/* SPLICER service worker — etapa 2
   - Online: SEMPRE busca da rede (tela e arquivos), para nunca servir versão velha.
   - Guarda cópia dos estáticos só para funcionar sem sinal.
   - Sem sinal: página /static/offline.html (navegação) ou cópia guardada (estáticos). */
const CACHE = 'splicer-static-v3';
const PRECACHE = [
  '/static/offline.html',
  '/static/icons/icon-192.png',
  '/static/icons/apple-touch-icon.png',
  '/static/img/logo.png',
  '/static/css/app.css',
  '/static/style.css',
  '/static/js/lang.js'
];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;                 // envios (POST) nunca passam pelo cache
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;

  // Navegação (páginas): sempre rede; sem sinal -> página offline
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => caches.match('/static/offline.html')));
    return;
  }

  // v215 — arquivo com versão no endereço (?h=) e fontes: usa a cópia do aparelho; versão nova tem endereço novo
  if (url.pathname.startsWith('/static/') && (url.searchParams.has('h') || url.pathname.startsWith('/static/fonts/'))) {
    e.respondWith(caches.open(CACHE).then(async (cache) => {
      const tem = await cache.match(req);
      if (tem) return tem;
      try {
        const res = await fetch(req);
        if (res && res.ok) {
          const c = res.clone();
          e.waitUntil(cache.keys().then((ks) => Promise.all(ks.filter((k) => { const u = new URL(k.url); return u.pathname === url.pathname && u.searchParams.has('h'); }).map((k) => cache.delete(k)))).then(() => cache.put(req, c)));
        }
        return res;
      } catch (err) {
        const velha = await cache.match(req, { ignoreSearch: true });
        if (velha) return velha;
        throw err;
      }
    }));
    return;
  }

  // Estáticos (menos fotos enviadas): REDE PRIMEIRO; guarda cópia; sem sinal usa a cópia
  if (url.pathname.startsWith('/static/') && !url.pathname.startsWith('/static/uploads/')) {
    e.respondWith(
      fetch(req)
        .then((res) => { if (res && res.ok) { const c = res.clone(); caches.open(CACHE).then((cache) => cache.put(req, c)); } return res; })
        .catch(() => caches.match(req))
    );
  }
});
