// Bump to drop old caches. API responses are never cached here: saved articles
// live in IndexedDB, managed per user by the app (lib/components/article/offline.ts).
const VERSION = 'v1';
const SHELL_CACHE = `newsy-shell-${VERSION}`;
const ASSET_CACHE = `newsy-assets-${VERSION}`;
const OFFLINE_URL = '/__offline';
const MAX_ASSETS = 200;

// Saved article HTML is only ever shown in a sandboxed iframe without scripts.
const OFFLINE_PAGE = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>newsy - offline</title>
<style>
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:42rem;margin:0 auto;padding:1rem;overflow-wrap:anywhere}
button{font:inherit;padding:.6rem .8rem;border:1px solid #8886;border-radius:.5rem;background:none;color:inherit;cursor:pointer}
li button{width:100%;text-align:left;margin-bottom:.5rem}
ul{list-style:none;padding:0}
small{display:block;opacity:.7}
iframe{width:100%;height:75vh;border:1px solid #8886;border-radius:.5rem;background:#fff}
</style>
</head>
<body>
<h1>You are offline</h1>
<p id="status">Loading saved articles...</p>
<button type="button" id="retry">Try again</button>
<div id="reader" hidden>
<p><button type="button" id="back">Back to list</button></p>
<h2 id="title" tabindex="-1"></h2>
<iframe id="frame" sandbox="" title="Article"></iframe>
</div>
<ul id="list"></ul>
<script>
const el = (id) => document.getElementById(id);
el('retry').onclick = () => location.reload();
el('back').onclick = () => { el('reader').hidden = true; el('list').hidden = false; };
function show(article) {
  el('title').textContent = article.title;
  el('frame').srcdoc = '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \\'none\\'; style-src \\'unsafe-inline\\'; img-src data:"><style>body{font:16px/1.5 system-ui,sans-serif;color:#111;overflow-wrap:anywhere}img,table,pre{max-width:100%}</style>' + article.content;
  el('list').hidden = true;
  el('reader').hidden = false;
  el('title').focus();
}
function render(articles) {
  el('status').textContent = articles.length ? 'Saved articles you can read now:' : 'No saved articles on this device. Star articles while online to read them here.';
  articles.sort((a, b) => (b.published_datetime || '').localeCompare(a.published_datetime || ''));
  for (const article of articles) {
    const item = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = article.title;
    const source = document.createElement('small');
    source.textContent = article.source || '';
    button.append(source);
    button.onclick = () => show(article);
    item.append(button);
    el('list').append(item);
  }
}
const open = indexedDB.open('newsy-offline', 1);
open.onupgradeneeded = () => {
  open.result.createObjectStore('articles', { keyPath: 'link' });
  open.result.createObjectStore('meta');
};
open.onerror = () => { el('status').textContent = 'Saved articles could not be read.'; };
open.onsuccess = () => {
  const all = open.result.transaction('articles').objectStore('articles').getAll();
  all.onsuccess = () => render(all.result);
  all.onerror = open.onerror;
};
</script>
</body>
</html>`;

self.addEventListener('install', (event) => {
	event.waitUntil(
		caches
			.open(SHELL_CACHE)
			.then((cache) =>
				cache.put(
					OFFLINE_URL,
					new Response(OFFLINE_PAGE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } })
				)
			)
			.then(() => self.skipWaiting())
	);
});

self.addEventListener('activate', (event) => {
	event.waitUntil(
		caches
			.keys()
			.then((names) =>
				Promise.all(
					names
						.filter((n) => n.startsWith('newsy-') && n !== SHELL_CACHE && n !== ASSET_CACHE)
						.map((n) => caches.delete(n))
				)
			)
			.then(() => self.clients.claim())
	);
});

async function cacheFirst(request) {
	const cache = await caches.open(ASSET_CACHE);
	const hit = await cache.match(request);
	if (hit) return hit;
	const response = await fetch(request);
	if (response.ok) {
		await cache.put(request, response.clone());
		const keys = await cache.keys();
		await Promise.all(keys.slice(0, Math.max(0, keys.length - MAX_ASSETS)).map((k) => cache.delete(k)));
	}
	return response;
}

self.addEventListener('fetch', (event) => {
	const { request } = event;
	const url = new URL(request.url);
	if (request.method !== 'GET' || url.origin !== self.location.origin) return;
	if (url.pathname.startsWith('/api')) return;

	if (url.pathname.startsWith('/_app/immutable/')) {
		event.respondWith(cacheFirst(request));
	} else if (request.mode === 'navigate') {
		// Pages carry private data, so they are never stored.
		event.respondWith(
			fetch(request).catch(async () => (await caches.match(OFFLINE_URL)) || Response.error())
		);
	}
});

self.addEventListener('push', (event) => {
	if (!event.data) {
		return;
	}

	let payload = {};
	try {
		payload = event.data.json();
	} catch {
		payload = { title: 'newsy', body: event.data.text() };
	}

	const title = payload.title || 'newsy';
	const options = {
		body: payload.body || '',
		icon: '/favicon.svg',
		badge: '/favicon.svg',
		tag: payload.tag || 'newsy-notification',
		data: {
			url: payload.url || '/feeds'
		}
	};

	event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
	event.notification.close();
	const targetUrl = event.notification.data?.url || '/feeds';

	event.waitUntil(
		self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
			for (const client of clients) {
				if ('focus' in client) {
					client.navigate(targetUrl);
					return client.focus();
				}
			}

			if (self.clients.openWindow) {
				return self.clients.openWindow(targetUrl);
			}

			return undefined;
		})
	);
});
