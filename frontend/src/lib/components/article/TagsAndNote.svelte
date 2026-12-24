<script lang="ts">
	import { onMount } from 'svelte';
	import { X } from '@lucide/svelte';
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';

	// Mount inside {#key articleId}: it loads once.
	let { articleId }: { articleId: number } = $props();

	let tags = $state<string[]>([]);
	let note = $state('');
	let draft = $state('');
	let loading = $state(true);
	let failed = $state(false);
	let saving = $state(false);
	const uid = $props.id();

	async function load() {
		loading = true;
		failed = false;
		try {
			const response = await fetch(`/api/library/articles/${articleId}`);
			if (!response.ok) throw new Error();
			const data = await response.json();
			tags = data.tags.map((t: { name: string }) => t.name);
			note = data.note;
		} catch {
			failed = true;
		} finally {
			loading = false;
		}
	}

	async function save(nextTags: string[]) {
		saving = true;
		try {
			const response = await fetch(`/api/library/articles/${articleId}`, {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ tags: nextTags, note })
			});
			if (!response.ok) throw new Error();
			const data = await response.json();
			tags = data.tags.map((t: { name: string }) => t.name);
			note = data.note;
			toast.success('Saved');
			return true;
		} catch {
			toast.error('Could not save');
			return false;
		} finally {
			saving = false;
		}
	}

	async function addTag(event: Event) {
		event.preventDefault();
		const name = draft.trim();
		if (name && (await save([...tags, name]))) draft = '';
	}

	onMount(load);
</script>

<details class="rounded-lg border p-3 text-sm">
	<summary class="cursor-pointer font-medium">
		Tags and note{tags.length ? `: ${tags.join(', ')}` : ''}{note ? ' (has note)' : ''}
	</summary>
	{#if loading}
		<p class="pt-3 text-muted-foreground">Loading...</p>
	{:else if failed}
		<p class="pt-3 text-destructive">Could not load tags.</p>
		<Button variant="outline" size="sm" class="mt-2" onclick={load}>Try again</Button>
	{:else}
		<div class="flex flex-col gap-3 pt-3">
			{#if tags.length}
				<ul class="flex flex-wrap gap-2">
					{#each tags as tag (tag)}
						<li class="flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs">
							<span class="break-all">{tag}</span>
							<button
								type="button"
								aria-label={`Remove tag ${tag}`}
								disabled={saving}
								onclick={() => save(tags.filter((t) => t !== tag))}
							>
								<X class="size-3" />
							</button>
						</li>
					{/each}
				</ul>
			{/if}
			<form class="flex gap-2" onsubmit={addTag}>
				<Input
					bind:value={draft}
					maxlength={50}
					placeholder="Add a tag"
					aria-label="Add a tag"
					class="min-w-0 flex-1"
				/>
				<Button
					type="submit"
					variant="outline"
					size="sm"
					disabled={saving || !draft.trim() || tags.length >= 20}>Add</Button
				>
			</form>
			<label class="flex flex-col gap-1" for={`${uid}-note`}>
				<span>Note</span>
				<textarea
					id={`${uid}-note`}
					bind:value={note}
					maxlength="10000"
					rows="3"
					class="w-full rounded-md border bg-transparent p-2"
				></textarea>
			</label>
			<Button size="sm" class="self-end" disabled={saving} onclick={() => save(tags)}>
				Save note
			</Button>
		</div>
	{/if}
</details>
