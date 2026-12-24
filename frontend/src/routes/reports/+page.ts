import type { PageLoad } from './$types.js';

export const load: PageLoad = async ({ fetch }) => {
	const get = async <T>(url: string, fallback: T) => {
		try {
			const response = await fetch(url);
			return response.ok ? await response.json() : fallback;
		} catch (error) {
			console.error(`Error loading ${url}:`, error);
			return fallback;
		}
	};

	const [schedules, files, categories, runs, saved, zone] = await Promise.all([
		get('/api/reports/schedules', []),
		get('/api/reports/files', []),
		get('/api/categories', []),
		get('/api/reports/runs', []),
		get('/api/saved-searches', { saved_searches: [] }),
		get('/api/reports/timezone', { timezone: 'UTC' })
	]);

	return {
		schedules,
		files,
		categories,
		runs,
		searches: saved.saved_searches,
		timezone: zone.timezone as string
	};
};
