<script lang="ts">
	import { onMount } from 'svelte';
	import { ArrowLeft } from '@lucide/svelte';
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Badge from '$lib/components/ui/badge/index.svelte';
	import Card from '$lib/components/ui/card/index.svelte';

	type Status = 'ok' | 'failing' | 'stale' | 'paused';
	type Feed = {
		id: number;
		name: string;
		url: string;
		category: string;
		status: Status;
		error_count: number;
		error: string | null;
		last_checked_at: string | null;
		last_article_at: string | null;
		articles_7d: number;
		gave_up?: boolean;
	};

	// Worst first; also the order of the filter buttons.
	const ORDER: Status[] = ['failing', 'stale', 'paused', 'ok'];
	const LABEL: Record<Status, string> = {
		failing: 'Failing',
		stale: 'Stale',
		paused: 'Paused',
		ok: 'OK'
	};

	let feeds = $state<Feed[]>([]);
	let loading = $state(true);
	let failed = $state(false);
	let filter = $state<Status | 'all'>('all');
	let retrying = $state<number | null>(null);

	const shown = $derived(
		feeds
			.filter((f) => filter === 'all' || f.status === filter)
			.sort(
				(a, b) =>
					ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || a.name.localeCompare(b.name)
			)
	);
	const count = (status: Status) => feeds.filter((f) => f.status === status).length;
	const gaveUp = (feed: Feed) => feed.gave_up ?? feed.error_count >= 10;

	function when(value: string | null) {
		return value
			? new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
			: 'never';
	}

	async function load() {
		failed = false;
		try {
			const response = await fetch('/api/feed-health');
			if (!response.ok) throw new Error();
			feeds = (await response.json()).feeds;
		} catch {
			failed = true;
		} finally {
			loading = false;
		}
	}

	async function retry(feed: Feed) {
		retrying = feed.id;
		try {
			const response = await fetch(`/api/feed-health/${feed.id}/retry`, { method: 'POST' });
			if (!response.ok) throw new Error();
			toast.success('Retry queued');
			await load();
		} catch {
			toast.error('Retry failed');
		} finally {
			retrying = null;
		}
	}

	onMount(load);
</script>

<svelte:head><title>Feed health - newsy</title></svelte:head>

<div class="h-full overflow-auto">
	<div class="mx-auto flex max-w-3xl flex-col gap-4 px-4 py-6">
		<div class="flex items-center gap-2">
			<Button href="/feeds" variant="ghost" size="icon" aria-label="Back to feeds">
				<ArrowLeft class="size-4" />
			</Button>
			<h1 class="text-xl font-bold sm:text-2xl">Feed health</h1>
		</div>

		{#if loading}
			<p class="text-muted-foreground">Loading...</p>
		{:else if failed}
			<p class="text-destructive">Could not load feed health.</p>
			<Button variant="outline" class="self-start" onclick={load}>Try again</Button>
		{:else if !feeds.length}
			<p class="text-muted-foreground">No feeds yet.</p>
		{:else}
			<div class="flex flex-wrap gap-2" role="group" aria-label="Filter by status">
				<Button
					size="sm"
					variant={filter === 'all' ? 'default' : 'outline'}
					aria-pressed={filter === 'all'}
					onclick={() => (filter = 'all')}>All ({feeds.length})</Button
				>
				{#each ORDER as status (status)}
					<Button
						size="sm"
						variant={filter === status ? 'default' : 'outline'}
						aria-pressed={filter === status}
						onclick={() => (filter = status)}>{LABEL[status]} ({count(status)})</Button
					>
				{/each}
			</div>

			{#if !shown.length}
				<p class="text-muted-foreground">No feeds with this status.</p>
			{/if}
			{#each shown as feed (feed.id)}
				<Card class="p-4">
					<div class="flex flex-col gap-2 text-sm">
						<div class="flex flex-wrap items-center gap-2">
							<h2 class="min-w-0 font-semibold break-words">{feed.name}</h2>
							<Badge variant={feed.status === 'failing' ? 'destructive' : 'secondary'}>
								{LABEL[feed.status] ?? feed.status}
							</Badge>
							<span class="text-xs text-muted-foreground">{feed.category}</span>
						</div>
						<p class="text-xs break-all text-muted-foreground">{feed.url}</p>
						{#if feed.error}
							<p class="break-words text-destructive">{feed.error}</p>
						{/if}
						{#if gaveUp(feed)}
							<p>Checking stopped after 10 errors. Retry to start again.</p>
						{/if}
						<dl class="grid grid-cols-1 gap-x-4 text-xs text-muted-foreground sm:grid-cols-3">
							<div><dt class="inline">Last article:</dt> <dd class="inline">{when(feed.last_article_at)}</dd></div>
							<div><dt class="inline">Last check:</dt> <dd class="inline">{when(feed.last_checked_at)}</dd></div>
							<div><dt class="inline">Past 7 days:</dt> <dd class="inline">{feed.articles_7d}</dd></div>
						</dl>
						{#if feed.status !== 'ok' && !feed.url.startsWith('newsletter://')}
							<Button
								variant="outline"
								size="sm"
								class="self-start"
								disabled={retrying !== null}
								onclick={() => retry(feed)}
							>
								{retrying === feed.id ? 'Retrying...' : 'Retry'}
							</Button>
						{/if}
					</div>
				</Card>
			{/each}
		{/if}
	</div>
</div>
