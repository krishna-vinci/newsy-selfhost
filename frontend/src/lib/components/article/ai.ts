export type AiInfo = {
	status: 'match' | 'reject' | 'unsure' | 'pending' | 'skipped';
	probability: number | null;
	important: number | null;
	clickbait: number | null;
};

export const isNewsletter = (link: string) => link.startsWith('newsletter://');

export function scoreLabel(ai: AiInfo): string {
	if (ai.status === 'pending') return 'Pending';
	if (ai.status === 'unsure') return 'Unsure';
	if (ai.probability === null) return 'Not checked';
	return `${Math.round(ai.probability * 100)}%`;
}

export function explain(ai: AiInfo): string {
	const parts: string[] = [];
	if (ai.status === 'pending') parts.push('AI has not checked this yet');
	else if (ai.status === 'unsure') parts.push('AI is not sure this matches');
	else if (ai.status === 'skipped') parts.push('Skipped: too old when it arrived');
	else if (ai.probability !== null) parts.push(`${Math.round(ai.probability * 100)}% match`);
	if (ai.status === 'reject') parts.push('filtered out');
	if ((ai.important ?? 0) >= 0.5) parts.push('important');
	// Clickbait is a score whose scale the server defines; 0.5 and up counts.
	if ((ai.clickbait ?? 0) >= 0.5) parts.push('possible clickbait');
	return parts.join(' · ');
}

/** Name → id of the categories that use AI filtering. */
export async function loadAiCategories(): Promise<Record<string, number>> {
	try {
		const response = await fetch('/api/categories');
		if (!response.ok) return {};
		const data = await response.json();
		const list = Array.isArray(data) ? data : (data.categories ?? []);
		return Object.fromEntries(
			list
				.filter((c: { ai_enabled?: boolean; ai_prompt?: string }) => c.ai_enabled && c.ai_prompt)
				.map((c: { name: string; id: number }) => [c.name, c.id])
		);
	} catch {
		return {};
	}
}

export async function sendFeedback(
	articleId: number,
	categoryId: number,
	verdict: 'up' | 'down'
): Promise<AiInfo['status']> {
	const response = await fetch('/api/ai/feedback', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ article_id: articleId, category_id: categoryId, verdict })
	});
	if (!response.ok) throw new Error('Feedback failed');
	return (await response.json()).status;
}
