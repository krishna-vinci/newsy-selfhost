<script lang="ts">
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { Loader2 } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import AiProviders, { type AiProvider } from './AiProviders.svelte';
	import { api, errorText, fieldClass, formatTime } from './api.ts';

	let settings = $state<any>(null);
	let providers = $state<AiProvider[]>([]);
	let providersError = $state('');
	let usage = $state<any>(null);
	let status = $state<{ state: string; message: string; pending?: number } | null>(null);
	let loading = $state(true);
	let loadError = $state('');
	let usageError = $state('');
	let saving = $state(false);
	let budget = $state<number | string>('');
	let secondOpinion = $state(true);
	let topicsEverywhere = $state(false);
	type Role = 'classifier' | 'chat';
	const roles: { role: Role; label: string; hint: string }[] = [
		{ role: 'classifier', label: 'Filtering', hint: 'Decides which articles match, like Jev.' },
		{ role: 'chat', label: 'Writing', hint: 'Writes summaries and report briefings.' }
	];
	let chosen = $state<Record<Role, { provider: string; model: string }>>({
		classifier: { provider: '', model: '' },
		chat: { provider: '', model: '' }
	});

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

	const providersFor = (role: Role) => providers.filter((p) => p.connected && p[role].length);
	const modelsFor = (role: Role) => providers.find((p) => p.id === chosen[role].provider)?.[role] ?? [];
	const changed = (role: Role) =>
		chosen[role].provider !== settings[`${role}_provider`] ||
		chosen[role].model !== settings[`${role}_model`];

	function pickProvider(role: Role, id: string) {
		const provider = providers.find((p) => p.id === id) as any;
		chosen[role] = { provider: id, model: provider?.[`default_${role}`] ?? '' };
	}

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
		for (const { role } of roles)
			chosen[role] = { provider: data[`${role}_provider`], model: data[`${role}_model`] };
		secondOpinion = data.second_opinion;
		topicsEverywhere = data.topics_everywhere;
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

	async function loadProviders() {
		providersError = '';
		try {
			providers = (await api('/api/ai/providers')).providers;
		} catch (error) {
			providersError = errorText(error);
		}
	}

	async function providersChanged() {
		await loadProviders();
		try {
			apply(await api('/api/ai/settings'));
		} catch (error) {
			toast.error(errorText(error));
		}
		await refreshUsage();
	}

	async function load() {
		loading = true;
		loadError = '';
		refreshUsage();
		try {
			await loadProviders();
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
		for (const { role } of roles) {
			if (!changed(role)) continue;
			body[`${role}_provider`] = chosen[role].provider;
			body[`${role}_model`] = chosen[role].model;
		}
		if (budget !== '' && budget !== null) body.daily_token_budget = Math.floor(Number(budget));
		body.second_opinion = secondOpinion;
		body.topics_everywhere = topicsEverywhere;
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
		{#if providersError}
			<p class="text-sm text-destructive" role="alert">{providersError}</p>
			<Button size="sm" variant="outline" onclick={load}>Try again</Button>
		{:else}
			<AiProviders {providers} onchange={providersChanged} />
		{/if}
		<form class="space-y-4 rounded-lg border bg-background p-3 sm:p-4" onsubmit={save}>
			<h4 class="text-sm font-semibold">What does what</h4>
			{#each roles as { role, label, hint } (role)}
				<fieldset class="min-w-0 space-y-1.5">
					<legend class="text-sm font-medium">{label}</legend>
					<p class="text-xs text-muted-foreground">{hint}</p>
					{#if !providersFor(role).length}
						<p class="text-sm">Connect a provider for {label.toLowerCase()} above.</p>
					{:else}
						<div class="grid gap-2 sm:grid-cols-2">
							<select
								aria-label={`${label} provider`}
								class={fieldClass}
								value={chosen[role].provider}
								onchange={(event) => pickProvider(role, event.currentTarget.value)}
							>
								{#if !providersFor(role).some((p) => p.id === chosen[role].provider)}
									<option value={chosen[role].provider} disabled>Choose a provider</option>
								{/if}
								{#each providersFor(role) as provider (provider.id)}
									<option value={provider.id}>{provider.name}</option>
								{/each}
							</select>
							<select aria-label={`${label} model`} class={fieldClass} bind:value={chosen[role].model}>
								{#each modelsFor(role) as model (model)}
									<option value={model}>{model}</option>
								{/each}
							</select>
						</div>
						{#if role === 'classifier' && changed('classifier')}
							<p class="text-xs text-muted-foreground">
								Models score differently. After saving, use “Test this filter” and adjust the strictness if needed.
							</p>
						{/if}
					{/if}
				</fieldset>
			{/each}
			<label class="flex items-start gap-2 text-sm">
				<input type="checkbox" class="mt-1" bind:checked={secondOpinion} />
				<span
					>Ask the writing model about close calls
					<span class="block text-xs text-muted-foreground"
						>Off: the filtering score alone decides, and nothing goes to Unsure.</span
					></span
				>
			</label>
			<label class="flex items-start gap-2 text-sm">
				<input type="checkbox" class="mt-1" bind:checked={topicsEverywhere} />
				<span
					>Run topic filters in every category
					<span class="block text-xs text-muted-foreground"
						>Off: topic filters only run in categories where AI is on.</span
					></span
				>
			</label>
			<div class="space-y-1.5">
				<label for="ai-budget" class="text-sm font-medium">Daily token budget for filtering</label>
				<Input id="ai-budget" type="number" min="0" step="1" bind:value={budget} />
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
								<th class="py-1 text-right font-medium">List price</th>
							</tr>
						</thead>
						<tbody>
							{#each usage.month as row}
								<tr class="border-b last:border-0">
									<td class="py-1.5 pr-2">
										{String(row.feature).replaceAll('_', ' ')}
										<span class="block break-all text-muted-foreground">{row.provider} · {row.model}</span>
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
