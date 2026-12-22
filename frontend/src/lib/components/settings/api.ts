/** JSON fetch for the settings sections. Throws an Error with a short, readable message. */
export async function api<T = any>(url: string, method = 'GET', body?: unknown): Promise<T> {
	const response = await fetch(url, {
		method,
		headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
		body: body === undefined ? undefined : JSON.stringify(body)
	});
	const data = await response.json().catch(() => null);
	if (!response.ok) {
		const detail = data?.detail ?? data?.error;
		throw new Error(typeof detail === 'string' ? detail : `Request failed (${response.status})`);
	}
	return data as T;
}

export const errorText = (error: unknown) =>
	error instanceof Error ? error.message : 'Something went wrong';

export function formatTime(value: string | null | undefined): string {
	if (!value) return 'Never';
	const date = new Date(value);
	return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

export const fieldClass =
	'w-full min-w-0 rounded-md border border-input bg-background px-3 py-2 text-sm focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:opacity-50';
