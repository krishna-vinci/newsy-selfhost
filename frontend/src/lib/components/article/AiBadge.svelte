<script lang="ts">
	import { ThumbsDown, ThumbsUp } from '@lucide/svelte';
	import { toast } from 'svelte-sonner';
	import { explain, scoreLabel, sendFeedback, type AiInfo } from './ai.ts';

	let {
		ai,
		articleId,
		categoryId,
		onFeedback
	}: {
		ai: AiInfo;
		articleId: number;
		categoryId: number | undefined;
		onFeedback: (status: AiInfo['status']) => void;
	} = $props();

	let open = $state(false);
	let busy = $state(false);

	async function vote(verdict: 'up' | 'down') {
		if (!categoryId) return;
		busy = true;
		try {
			const status = await sendFeedback(articleId, categoryId, verdict);
			toast.success('Thanks, noted');
			onFeedback(status);
		} catch {
			toast.error('Could not save your feedback');
		} finally {
			busy = false;
		}
	}
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
<div class="flex flex-wrap items-center gap-1 text-xs" onclick={(e) => e.stopPropagation()}>
	<button
		type="button"
		class="rounded-full border border-purple-500/40 bg-purple-500/10 px-2 py-0.5 font-medium"
		title={explain(ai)}
		aria-label={`AI: ${explain(ai)}`}
		aria-expanded={open}
		onclick={() => (open = !open)}
	>
		{scoreLabel(ai)}
	</button>
	{#if categoryId}
		<button
			type="button"
			class="rounded p-1.5 text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50"
			disabled={busy}
			title="More like this"
			aria-label="More like this"
			onclick={() => vote('up')}
		>
			<ThumbsUp class="size-3.5" />
		</button>
		<button
			type="button"
			class="rounded p-1.5 text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50"
			disabled={busy}
			title="Less like this"
			aria-label="Less like this"
			onclick={() => vote('down')}
		>
			<ThumbsDown class="size-3.5" />
		</button>
	{/if}
	{#if open}
		<span class="basis-full text-muted-foreground">{explain(ai)}</span>
	{/if}
</div>
