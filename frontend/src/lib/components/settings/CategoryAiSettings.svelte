<script lang="ts">
	import { toast } from 'svelte-sonner';
	import { ChevronDown, Loader2 } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import * as Switch from '$lib/components/ui/switch/index.ts';
	import { api, errorText, fieldClass } from './api.ts';

	type AiSettings = {
		ai_prompt: string;
		ai_enabled: boolean;
		ai_threshold: number;
		ai_fail_mode: 'open' | 'hold';
		ai_notify_important_only: boolean;
	};
	type PreviewItem = {
		article_id: number;
		title: string;
		source: string;
		probability: number | null;
		passes: boolean;
	};

	let {
		category
	}: {
		category: { id: number; name: string; ai_enabled: boolean; ai_prompt: string | null };
	} = $props();

	let open = $state(false);
	let form = $state<AiSettings | null>(null);
	let saved = $state('');
	let loadError = $state('');
	let saving = $state(false);
	let testing = $state(false);
	let rechecking = $state(false);
	let preview = $state<{ items: PreviewItem[]; tokens: number } | null>(null);
	let previewError = $state('');

	const dirty = $derived(form !== null && JSON.stringify(form) !== saved);
	const hasPrompt = $derived(Boolean(form?.ai_prompt.trim()));
	const uid = $derived(`cat-ai-${category.id}`);

	async function load() {
		loadError = '';
		try {
			const data = await api(`/api/category/${category.id}/ai-settings`);
			form = {
				ai_prompt: data.ai_prompt ?? '',
				ai_enabled: Boolean(data.ai_enabled),
				ai_threshold: Number((data.ai_threshold ?? 0.5).toFixed(2)),
				ai_fail_mode: data.ai_fail_mode === 'hold' ? 'hold' : 'open',
				ai_notify_important_only: Boolean(data.ai_notify_important_only)
			};
			saved = JSON.stringify(form);
		} catch (error) {
			loadError = errorText(error);
		}
	}

	function toggleOpen() {
		open = !open;
		if (open && !form) load();
	}

	async function save() {
		if (!form) return;
		saving = true;
		const sent = { ...form };
		try {
			await api(`/api/category/${category.id}/ai-settings`, 'PUT', sent);
			saved = JSON.stringify(sent);
			category.ai_enabled = sent.ai_enabled;
			category.ai_prompt = sent.ai_prompt;
			toast.success(`AI settings saved for ${category.name}`);
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			saving = false;
		}
	}

	async function test() {
		if (!form) return;
		testing = true;
		preview = null;
		previewError = '';
		try {
			const data = await api(`/api/category/${category.id}/ai-preview`, 'POST', {
				ai_prompt: form.ai_prompt,
				ai_threshold: form.ai_threshold,
				limit: 20
			});
			preview = { items: data?.items ?? [], tokens: data?.tokens ?? 0 };
		} catch (error) {
			previewError = errorText(error);
		} finally {
			testing = false;
		}
	}

	async function recheck() {
		rechecking = true;
		try {
			await api(`/api/category/${category.id}/reprocess-ai-filter`, 'POST');
			toast.success('Re-check started. It runs in the background.');
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			rechecking = false;
		}
	}
</script>

<div class="rounded-lg border border-border bg-background">
	<button
		type="button"
		class="flex w-full items-center justify-between gap-3 p-4 text-left"
		aria-expanded={open}
		onclick={toggleOpen}
	>
		<span class="flex min-w-0 items-center gap-3">
			<span class="truncate font-medium">{category.name}</span>
			{#if category.ai_enabled}
				<span class="shrink-0 rounded bg-green-500/10 px-2 py-1 text-xs text-green-500">AI on</span>
			{:else}
				<span class="shrink-0 rounded bg-muted px-2 py-1 text-xs text-muted-foreground">AI off</span
				>
			{/if}
		</span>
		<ChevronDown class="h-4 w-4 shrink-0 transition-transform {open ? 'rotate-180' : ''}" />
	</button>

	{#if open}
		<div class="border-t p-4">
			{#if loadError}
				<p class="text-sm text-destructive" role="alert">{loadError}</p>
				<Button size="sm" variant="outline" class="mt-2" onclick={load}>Try again</Button>
			{:else if !form}
				<p class="flex items-center text-sm text-muted-foreground">
					<Loader2 class="mr-2 h-4 w-4 animate-spin" />Loading…
				</p>
			{:else}
				<form
					class="space-y-4"
					onsubmit={(event) => {
						event.preventDefault();
						save();
					}}
				>
					<div class="flex items-center justify-between gap-3">
						<label for="{uid}-on" class="text-sm font-medium">Filter this category with AI</label>
						<Switch.Switch id="{uid}-on" bind:checked={form.ai_enabled} />
					</div>

					<div class="space-y-1.5">
						<label for="{uid}-prompt" class="text-sm font-medium">What do you want to see?</label>
						<textarea
							id="{uid}-prompt"
							bind:value={form.ai_prompt}
							rows="3"
							placeholder="e.g. Articles about machine learning and software development"
							class="{fieldClass} resize-y"
						></textarea>
					</div>

					<div class="space-y-1.5">
						<label for="{uid}-threshold" class="text-sm font-medium"
							>Strictness: {form.ai_threshold.toFixed(2)}</label
						>
						<input
							id="{uid}-threshold"
							type="range"
							min="0.2"
							max="0.9"
							step="0.01"
							bind:value={form.ai_threshold}
							class="w-full accent-primary"
						/>
						<div class="flex justify-between text-xs text-muted-foreground">
							<span>Show more</span><span>Show less</span>
						</div>
					</div>

					<div class="space-y-1.5">
						<label for="{uid}-fail" class="text-sm font-medium">When AI is unavailable</label>
						<select id="{uid}-fail" bind:value={form.ai_fail_mode} class={fieldClass}>
							<option value="open">Show the article</option>
							<option value="hold">Hold it until AI is back</option>
						</select>
					</div>

					<label class="flex items-center gap-2 text-sm">
						<input
							type="checkbox"
							bind:checked={form.ai_notify_important_only}
							class="h-4 w-4 accent-primary"
						/>
						Only notify for important articles
					</label>

					<div class="flex flex-wrap items-center gap-2">
						<Button type="submit" size="sm" disabled={saving || !dirty}>
							{saving ? 'Saving…' : 'Save'}
						</Button>
						<Button size="sm" variant="outline" onclick={test} disabled={testing || !hasPrompt}>
							{#if testing}<Loader2 class="h-4 w-4 animate-spin" />{/if}
							Test this filter
						</Button>
						<Button
							size="sm"
							variant="secondary"
							onclick={recheck}
							disabled={rechecking || saving || dirty || !form.ai_enabled || !hasPrompt}
						>
							Re-check last 7 days
						</Button>
						{#if dirty}<span class="text-xs text-muted-foreground">Unsaved changes</span>{/if}
					</div>
				</form>

				{#if previewError}
					<p class="mt-3 text-sm text-destructive" role="alert">{previewError}</p>
				{:else if preview}
					<div class="mt-4 space-y-2" aria-live="polite">
						<p class="text-xs text-muted-foreground">
							{preview.items.filter((item) => item.passes).length} of {preview.items.length} pass ·
							{preview.tokens.toLocaleString()} tokens used
						</p>
						{#if !preview.items.length}
							<p class="text-sm text-muted-foreground">No recent articles to test.</p>
						{/if}
						<ul class="space-y-2">
							{#each preview.items as item (item.article_id)}
								<li class="flex items-start gap-3 rounded-md border p-3">
									<div class="min-w-0 flex-1">
										<p class="text-sm break-words">{item.title}</p>
										<p class="text-xs text-muted-foreground">{item.source}</p>
									</div>
									<span
										class="shrink-0 rounded px-2 py-1 text-xs {item.passes
											? 'bg-green-500/10 text-green-500'
											: 'bg-muted text-muted-foreground'}"
									>
										{item.probability?.toFixed(2) ?? '–'} · {item.passes ? 'Passes' : 'Hidden'}
									</span>
								</li>
							{/each}
						</ul>
					</div>
				{/if}
			{/if}
		</div>
	{/if}
</div>
