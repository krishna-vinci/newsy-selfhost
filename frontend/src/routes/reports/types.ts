export type Schedule = {
	id: number;
	name: string | null;
	category: string;
	category_ids: number[];
	saved_search_ids: number[];
	schedule_type: 'daily' | 'weekly';
	schedule_hour: number;
	schedule_minute: number;
	weekday: number;
	ai_briefing: boolean;
	deliver_telegram: boolean;
	deliver_push: boolean;
	enabled: boolean;
	next_run_at: string | null;
};

export type Run = {
	id: number;
	schedule_id: number;
	status: 'running' | 'retrying' | 'success' | 'empty' | 'failed';
	trigger: 'schedule' | 'manual';
	error: string | null;
	article_count: number | null;
	started_at: string;
};

export type Named = { id: number; name: string };

export const WEEKDAYS = [
	'Monday',
	'Tuesday',
	'Wednesday',
	'Thursday',
	'Friday',
	'Saturday',
	'Sunday'
];

export async function api(url: string, method = 'GET', body?: unknown) {
	const response = await fetch(url, {
		method,
		headers: body ? { 'Content-Type': 'application/json' } : undefined,
		body: body ? JSON.stringify(body) : undefined
	});
	const data = await response.json().catch(() => ({}));
	if (!response.ok) {
		throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed');
	}
	return data;
}
