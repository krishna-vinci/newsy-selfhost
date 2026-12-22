<script lang="ts">
	import { Tag } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Dialog from '$lib/components/ui/dialog/index.svelte';

	type Item = {
		id: number;
		title: string;
		link: string;
		source: string;
		published_datetime: string;
		tags: string[];
		note: string;
	};

	let { onRead }: { onRead: (item: Item) => void } = $props();

	let open = $state(false);
	let tags = $state<{ id: number; name: string }[]>([]);
	let selected = $state('');
	let items = $state<Item[]>([]);
	let loading = $state(false);
	let failed = $state(false);
	let hasMore = $state(false);
	let request = 0;

	async function load(tag: string, append = false) {
		selected = tag;
		const mine = ++request;
		loading = true;
		failed = false;
		if (!append) items = [];
		try {
			const query = new URLSearchParams({ limit: '50', offset: String(items.length) });
			if (tag) query.set('tag', tag);
			const [list, names] = await Promise.all([
				fetch(`/api/library/articles?${query}`),
				fetch('/api/library/tags')
			]);
			if (!list.ok || !names.ok) throw new Error();
			const page = (await list.json()).items;
			const allTags = (await names.json()).tags;
			if (mine !== request) return;
			items = append ? [...items, ...page] : page;
			hasMore = page.length === 50;
			tags = allTags;
		} catch {
			if (mine === request) failed = true;
		} finally {
			if (mine === request) loading = false;
		}
	}
</script>

<Button
	variant="outline"
	size="icon"
	aria-label="Tags and notes"
	title="Tags and notes"
	onclick={() => {
		open = true;
		load('');
	}}
>
	<Tag class="size-4" />
</Button>

<Dialog bind:open title="Tags and notes" class="max-h-[90vh] overflow-y-auto">
	<div class="flex flex-wrap gap-2 pb-3" role="group" aria-label="Filter by tag">
		<Button variant={selected ? 'outline' : 'default'} size="sm" onclick={() => load('')}>
			All
		</Button>
		{#each tags as tag (tag.id)}
			<Button
				variant={selected === tag.name ? 'default' : 'outline'}
				size="sm"
				onclick={() => load(tag.name)}>{tag.name}</Button
			>
		{/each}
	</div>
	{#if failed}
		<p class="text-sm text-destructive">Could not load articles.</p>
		<Button variant="outline" size="sm" class="mt-2" onclick={() => load(selected)}>
			Try again
		</Button>
	{:else if !loading && !items.length}
		<p class="py-4 text-sm text-muted-foreground">
			Nothing here yet. Add a tag or note while reading an article.
		</p>
	{:else}
		<ul class="divide-y">
			{#each items as item (item.id)}
				<li class="py-3">
					<button
						type="button"
						class="text-left text-sm font-medium break-words hover:underline"
						onclick={() => {
							open = false;
							onRead(item);
						}}>{item.title}</button
					>
					<p class="text-xs break-words text-muted-foreground">
						{[item.source, ...item.tags].filter(Boolean).join(' · ')}
					</p>
					{#if item.note}
						<p class="mt-1 line-clamp-2 text-xs break-words">{item.note}</p>
					{/if}
				</li>
			{/each}
		</ul>
	{/if}
	{#if loading}
		<p class="py-4 text-sm text-muted-foreground">Loading...</p>
	{:else if hasMore && !failed}
		<Button variant="outline" size="sm" class="w-full" onclick={() => load(selected, true)}>
			Load more
		</Button>
	{/if}
</Dialog>
