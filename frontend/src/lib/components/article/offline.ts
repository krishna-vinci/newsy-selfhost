// Offline copies of saved articles, for one user at a time. The service worker's
// offline page reads the same database (see static/service-worker.js).
const DB_NAME = 'newsy-offline';
const MAX_SAVED = 200;

export type SavedArticle = {
	link: string;
	title: string;
	source?: string;
	published_datetime?: string;
};

let currentUser: number | null = null;

function openDb(): Promise<IDBDatabase> {
	return new Promise((resolve, reject) => {
		const request = indexedDB.open(DB_NAME, 1);
		request.onupgradeneeded = () => {
			request.result.createObjectStore('articles', { keyPath: 'link' });
			request.result.createObjectStore('meta');
		};
		request.onsuccess = () => resolve(request.result);
		request.onerror = () => reject(request.error);
	});
}

/** Run `work` in one transaction, only if the database still belongs to `userId`. */
async function withStore(userId: number, work: (articles: IDBObjectStore) => void) {
	const db = await openDb();
	try {
		await new Promise<void>((resolve, reject) => {
			const tx = db.transaction(['articles', 'meta'], 'readwrite');
			const owner = tx.objectStore('meta').get('user');
			owner.onsuccess = () => {
				if (owner.result === userId) work(tx.objectStore('articles'));
			};
			tx.oncomplete = () => resolve();
			tx.onerror = tx.onabort = () => reject(tx.error);
		});
	} finally {
		db.close();
	}
}

/** Call whenever the signed-in user changes; wipes another user's copies. */
export async function setOfflineUser(userId: number | null) {
	currentUser = userId;
	if (typeof indexedDB === 'undefined') return;
	const db = await openDb();
	try {
		await new Promise<void>((resolve, reject) => {
			const tx = db.transaction(['articles', 'meta'], 'readwrite');
			const meta = tx.objectStore('meta');
			const owner = meta.get('user');
			owner.onsuccess = () => {
				if (userId !== null && owner.result === userId) return;
				tx.objectStore('articles').clear();
				if (userId === null) meta.delete('user');
				else meta.put(userId, 'user');
			};
			tx.oncomplete = () => resolve();
			tx.onerror = tx.onabort = () => reject(tx.error);
		});
	} finally {
		db.close();
	}
}

function trim(store: IDBObjectStore) {
	const all = store.getAll();
	all.onsuccess = () => {
		const sorted = all.result.sort((a, b) =>
			(b.published_datetime || '').localeCompare(a.published_datetime || '')
		);
		for (const old of sorted.slice(MAX_SAVED)) store.delete(old.link);
	};
}

export async function saveOffline(article: SavedArticle) {
	const userId = currentUser;
	if (userId === null) return;
	try {
		const response = await fetch(`/api/article-full-text?url=${encodeURIComponent(article.link)}`);
		if (!response.ok) return;
		const { content } = await response.json();
		const { link, title, source, published_datetime } = article;
		await withStore(userId, (store) => {
			store.put({ link, title, source, published_datetime, content: content || '' });
			trim(store);
		});
	} catch {
		// Offline copies are best effort.
	}
}

export async function removeOffline(link: string) {
	if (currentUser === null) return;
	await withStore(currentUser, (store) => store.delete(link)).catch(() => {});
}

/** Bring the offline copies in line with the starred list. */
export async function syncOffline() {
	const userId = currentUser;
	if (userId === null || !navigator.onLine) return;
	try {
		const response = await fetch(`/api/feeds?starred_only=true&limit=${MAX_SAVED}&offset=0`);
		if (!response.ok) return;
		const articles: SavedArticle[] = (await response.json()).articles ?? [];
		const wanted = new Set(articles.map((a) => a.link));
		const cached = new Set<string>();
		await withStore(userId, (store) => {
			const keys = store.getAllKeys();
			keys.onsuccess = () => {
				for (const key of keys.result as string[]) {
					if (wanted.has(key)) cached.add(key);
					else store.delete(key);
				}
			};
		});
		// One at a time: some need a live fetch on the server.
		for (const article of articles) {
			if (currentUser !== userId) return;
			if (!cached.has(article.link)) await saveOffline(article);
		}
	} catch {
		// Try again next visit.
	}
}
