<script lang="ts">
	import { onMount } from 'svelte';
	import { HeartPulse } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';

	let failing = $state(0);

	onMount(async () => {
		try {
			const response = await fetch('/api/feed-health');
			if (!response.ok) return;
			const { feeds } = await response.json();
			failing = feeds.filter((f: { status: string }) => f.status === 'failing').length;
		} catch {
			// The link still works without a count.
		}
	});
</script>

<Button
	href="/feed-health"
	variant="outline"
	size={failing ? 'sm' : 'icon'}
	aria-label={failing ? `Feed health: ${failing} failing` : 'Feed health'}
	title="Feed health"
>
	<HeartPulse class="size-4" />
	{#if failing}<span class="text-destructive">{failing}</span>{/if}
</Button>
