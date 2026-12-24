<script lang="ts">
	import { onMount } from 'svelte';
	import { X } from '@lucide/svelte';

	const KEY = 'newsy-ai-banner-dismissed';
	let status = $state<{ state: string; message?: string; pending?: number } | null>(null);
	let dismissed = $state(false);

	async function check() {
		if (document.visibilityState !== 'visible') return;
		try {
			const response = await fetch('/api/ai/status');
			if (response.ok) status = await response.json();
		} catch {
			// Keep the last known state.
		}
	}

	onMount(() => {
		dismissed = sessionStorage.getItem(KEY) === '1';
		check();
		const timer = setInterval(check, 5 * 60 * 1000);
		return () => clearInterval(timer);
	});
</script>

{#if !dismissed && (status?.state === 'degraded' || status?.state === 'budget')}
	<div
		role="status"
		class="mb-4 flex items-start gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-sm"
	>
		<p class="min-w-0 flex-1">
			{status.message ||
				(status.state === 'budget'
					? 'Daily AI budget used up.'
					: 'AI filtering is having problems.')}
			{#if status.pending}
				<span class="text-muted-foreground">{status.pending} waiting.</span>
			{/if}
		</p>
		<button
			type="button"
			class="rounded p-1 hover:bg-muted"
			aria-label="Dismiss"
			onclick={() => {
				dismissed = true;
				sessionStorage.setItem(KEY, '1');
			}}
		>
			<X class="size-4" />
		</button>
	</div>
{/if}
