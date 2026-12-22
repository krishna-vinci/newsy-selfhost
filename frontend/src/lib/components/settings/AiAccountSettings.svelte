<script lang="ts">
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { Loader2 } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import { api, errorText, fieldClass, formatTime } from './api.ts';

	let settings = $state<any>(null);
	let models = $state<{ classifier: string[]; chat: string[] }>({ classifier: [], chat: [] });
	let usage = $state<any>(null);
	let status = $state<{ state: string; message: string; pending?: number } | null>(null);
	let loading = $state(true);
	let loadError = $state('');
	let usageError = $state('');
	let saving = $state(false);
	let classifierModel = $state('');
	let chatModel = $state('');
	let budget = $state<number | string>('');
	let apiKey = $state('');

	const stateStyles: Record<string, string> = {
		ok: 'border-green-500/30 bg-green-500/10',
		degraded: 'border-amber-500/30 bg-amber-500/10',
		budget: 'border-amber-500/30 bg-amber-500/10',
		not_configured: 'border-border bg-muted'
	};
	const stateLabels: Record<string, string> = {
		ok: 'AI is working',
		degraded: 'AI is having trouble',
		budget: 'Daily budget used up',
		not_configured: 'AI is not set up'
	};

	const withCurrent = (list: string[], current: string) =>
		current && !list.includes(current) ? [current, ...list] : list;

	const today = $derived(usage?.today);
	const percentToday = $derived(
		today?.budget > 0 ? Math.min(100, Math.round((today.input_tokens / today.budget) * 100)) : 0
	);
	const quotaRows = $derived(
		(['rolling', 'weekly', 'monthly'] as const).flatMap((key) => {
			const entry = usage?.quota?.[key];
			if (!entry || typeof entry !== 'object') return [];
			const raw =
				entry.percentUsed ??
				entry.percent_used ??
				entry.usedPercent ??
				entry.usagePercent ??
				entry['percent used'] ??
				entry.percent;
			const percent = raw == null || Number.isNaN(Number(raw)) ? null : Number(raw);
			return [{ key, percent, status: entry.status, resetsAt: entry.resetsAt ?? entry.resets_at }];
		})
	);

	function apply(data: any) {
		settings = data;
		classifierModel = data.classifier_model ?? '';
		chatModel = data.chat_model ?? '';
		budget = data.daily_token_budget ?? '';
	}

	async function refreshUsage() {
		usageError = '';
		const [usageResult, statusResult] = await Promise.allSettled([
			api('/api/ai/usage'),
			api('/api/ai/status')
		]);
		if (usageResult.status === 'fulfilled') usage = usageResult.value;
		else usageError = errorText(usageResult.reason);
		status = statusResult.status === 'fulfilled' ? statusResult.value : null;
	}

	async function load() {
		loading = true;
		loadError = '';
		refreshUsage();
		api('/api/ai/models')
			.then((data) => (models = { classifier: data?.classifier ?? [], chat: data?.chat ?? [] }))
			.catch(() => {});
		try {
			apply(await api('/api/ai/settings'));
		} catch (error) {
			loadError = errorText(error);
		} finally {
			loading = false;
		}
	}

	async function put(body: Record<string, unknown>, message: string) {
		saving = true;
		try {
			apply(await api('/api/ai/settings', 'PUT', body));
			if ('api_key' in body) apiKey = '';
			toast.success(message);
			await refreshUsage();
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			saving = false;
		}
	}

	function save(event: SubmitEvent) {
		event.preventDefault();
		const body: Record<string, unknown> = {};
		if (classifierModel) body.classifier_model = classifierModel;
		if (chatModel) body.chat_model = chatModel;
		if (budget !== '' && budget !== null) body.daily_token_budget = Math.floor(Number(budget));
		if (apiKey.trim()) body.api_key = apiKey.trim();
		put(body, 'AI settings saved');
	}

	onMount(load);
</script>

<div class="space-y-4">
	{#if status}
		<div class="rounded-md border p-3 {stateStyles[status.state] ?? 'border-border bg-muted'}" role="status">
			<p class="text-sm font-medium">{stateLabels[status.state] ?? status.state}</p>
			{#if status.message}<p class="text-xs text-muted-foreground">{status.message}</p>{/if}
			{#if status.pending}
				<p class="text-xs text-muted-foreground">{status.pending} articles waiting for AI</p>
			{/if}
		</div>
	{/if}

	{#if loading}
		<p class="flex items-center text-sm text-muted-foreground">
			<Loader2 class="mr-2 h-4 w-4 animate-spin" />Loading AI settings…
		</p>
	{:else if loadError}
		<p class="text-sm text-destructive" role="alert">{loadError}</p>
		<Button size="sm" variant="outline" onclick={load}>Try again</Button>
	{:else if settings}
		<form class="space-y-4 rounded-lg border bg-background p-3 sm:p-4" onsubmit={save}>
			<h4 class="text-sm font-semibold">AI account</h4>
			<div class="grid gap-3 sm:grid-cols-2">
				<div class="min-w-0 space-y-1.5">
					<label for="ai-classifier" class="text-sm font-medium">Filtering model</label>
					<select id="ai-classifier" bind:value={classifierModel} class={fieldClass}>
						{#each withCurrent(models.classifier, settings.classifier_model) as model (model)}
							<option value={model}>{model}</option>
						{/each}
					</select>
				</div>
				<div class="min-w-0 space-y-1.5">
					<label for="ai-chat" class="text-sm font-medium">Writing model</label>
					<select id="ai-chat" bind:value={chatModel} class={fieldClass}>
						{#each withCurrent(models.chat, settings.chat_model) as model (model)}
							<option value={model}>{model}</option>
						{/each}
					</select>
				</div>
			</div>
			<div class="space-y-1.5">
				<label for="ai-budget" class="text-sm font-medium">Daily token budget</label>
				<Input id="ai-budget" type="number" min="0" step="1" bind:value={budget} />
			</div>
			<div class="space-y-1.5">
				<label for="ai-key" class="text-sm font-medium">Your own API key</label>
				<div class="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
					<span>{settings.has_own_key ? 'Using your own key' : 'Using the server key'}</span>
					{#if settings.has_own_key}
						<Button
							size="sm"
							variant="outline"
							disabled={saving}
							onclick={() => put({ api_key: '' }, 'Your key was removed')}>Remove</Button
						>
					{/if}
				</div>
				<Input
					id="ai-key"
					type="password"
					autocomplete="new-password"
					placeholder={settings.has_own_key ? 'Enter a new key to replace it' : 'Paste a key'}
					bind:value={apiKey}
				/>
			</div>
			<Button type="submit" size="sm" disabled={saving}>{saving ? 'Saving…' : 'Save'}</Button>
		</form>
	{/if}

	<div class="space-y-3 rounded-lg border bg-background p-3 sm:p-4">
		<h4 class="text-sm font-semibold">Usage</h4>
		{#if usageError}
			<p class="text-sm text-destructive" role="alert">{usageError}</p>
			<Button size="sm" variant="outline" onclick={refreshUsage}>Try again</Button>
		{:else if !usage}
			<p class="text-sm text-muted-foreground">Loading usage…</p>
		{:else}
			{#if today}
				<div class="space-y-1">
					<p class="text-sm">
						Today: {(today.input_tokens ?? 0).toLocaleString()}
						{today.budget != null ? `of ${today.budget.toLocaleString()} ` : ''}tokens
					</p>
					{#if today.budget > 0}
						<progress class="h-2 w-full accent-primary" max="100" value={percentToday} aria-label="Daily budget used"></progress>
					{/if}
				</div>
			{/if}
			{#if usage.month?.length}
				<div class="overflow-x-auto">
					<table class="w-full text-xs">
						<caption class="pb-1 text-left text-muted-foreground">This month</caption>
						<thead>
							<tr class="border-b text-left text-muted-foreground">
								<th class="py-1 pr-2 font-medium">Feature</th>
								<th class="py-1 pr-2 text-right font-medium">Tokens</th>
								<th class="py-1 text-right font-medium">Cost</th>
							</tr>
						</thead>
						<tbody>
							{#each usage.month as row}
								<tr class="border-b last:border-0">
									<td class="py-1.5 pr-2">
										{String(row.feature).replaceAll('_', ' ')}
										<span class="block break-all text-muted-foreground">{row.model}</span>
									</td>
									<td class="py-1.5 pr-2 text-right"
										>{((row.input_tokens ?? 0) + (row.output_tokens ?? 0)).toLocaleString()}</td
									>
									<td class="py-1.5 text-right">${Number(row.cost_usd ?? 0).toFixed(4)}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<p class="text-sm text-muted-foreground">No AI use this month.</p>
			{/if}
			{#if quotaRows.length}
				<div class="space-y-1 text-xs">
					<p class="text-sm font-medium">OpenCode Go quota</p>
					{#each quotaRows as row (row.key)}
						<p class="text-muted-foreground">
							<span class="capitalize">{row.key}</span>:
							{row.percent === null ? 'unknown' : `${Math.round(row.percent)}% used`}
							{#if row.status}· {row.status}{/if}
							{#if row.resetsAt}· resets {formatTime(row.resetsAt)}{/if}
						</p>
					{/each}
				</div>
			{/if}
		{/if}
	</div>
</div>
