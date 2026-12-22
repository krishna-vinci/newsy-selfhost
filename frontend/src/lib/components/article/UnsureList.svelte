<script lang="ts">
	import { onMount } from 'svelte';
	import { ThumbsDown, ThumbsUp } from '@lucide/svelte';
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Dialog from '$lib/components/ui/dialog/index.svelte';
	import { isNewsletter, sendFeedback } from './ai.ts';

	type Item = {
		article_id: number;
		category_id: number;
		category: string;
		title: string;
		link: string;
		source: string;
		probability: number | null;
	};

	let {
		onRead,
		onChanged
	}: { onRead: (item: Item) => void; onChanged: (articleId: number) => void } = $props();

	let open = $state(false);
	let items = $state<Item[]>([]);
	let loading = $state(true);
	let failed = $state(false);

	async function load() {
		loading = true;
		failed = false;
		try {
			const response = await fetch('/api/ai/unsure?limit=100');
			if (!response.ok) throw new Error();
			items = (await response.json()).items;
		} catch {
			failed = true;
		} finally {
			loading = false;
		}
	}

	async function vote(item: Item, verdict: 'up' | 'down') {
		try {
			await sendFeedback(item.article_id, item.category_id, verdict);
			items = items.filter((i) => i !== item);
			onChanged(item.article_id);
		} catch {
			toast.error('Could not save your feedback');
		}
	}

	onMount(load);
</script>

<Button
	variant="outline"
	size="sm"
	onclick={() => {
		open = true;
		load();
	}}
>
	Unsure{items.length ? ` (${items.length}${items.length >= 100 ? '+' : ''})` : ''}
</Button>

<Dialog bind:open title="Unsure articles" class="max-h-[90vh] overflow-y-auto">
	{#if loading && !items.length}
		<p class="py-4 text-sm text-muted-foreground">Loading...</p>
	{:else if failed}
		<p class="text-sm text-destructive">Could not load the list.</p>
		<Button variant="outline" size="sm" class="mt-2" onclick={load}>Try again</Button>
	{:else if !items.length}
		<p class="py-4 text-sm text-muted-foreground">Nothing to review.</p>
	{:else}
		<ul class="divide-y">
			{#each items as item (`${item.article_id}-${item.category_id}`)}
				<li class="flex items-start gap-2 py-3">
					<div class="min-w-0 flex-1">
						{#if isNewsletter(item.link)}
							<button
								type="button"
								class="text-left text-sm font-medium break-words hover:underline"
								onclick={() => {
									open = false;
									onRead(item);
								}}>{item.title}</button
							>
						{:else}
							<a
								href={item.link}
								target="_blank"
								rel="noopener noreferrer"
								class="text-sm font-medium break-words hover:underline">{item.title}</a
							>
						{/if}
						<p class="text-xs text-muted-foreground">{item.source} · {item.category}</p>
					</div>
					<Button
						variant="outline"
						size="icon-sm"
						aria-label={`Show more like: ${item.title}`}
						onclick={() => vote(item, 'up')}
					>
						<ThumbsUp class="size-4" />
					</Button>
					<Button
						variant="outline"
						size="icon-sm"
						aria-label={`Show less like: ${item.title}`}
						onclick={() => vote(item, 'down')}
					>
						<ThumbsDown class="size-4" />
					</Button>
				</li>
			{/each}
		</ul>
	{/if}
</Dialog>
