<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { Loader2 } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import TimezonePicker from '$lib/components/TimezonePicker.svelte';
	import { api, errorText, fieldClass, formatTime } from './api.ts';

	let { onran = () => {} }: { onran?: () => void } = $props();

	const destinationLabels: Record<string, string> = {
		local: 'This server',
		s3: 'S3 storage',
		webdav: 'WebDAV'
	};

	let form = $state<{
		enabled: boolean;
		timezone: string;
		retention_count: number;
		destination: string;
	} | null>(null);
	let time = $state('03:00');
	let destinations = $state<string[]>(['local']);
	let runs = $state<any[]>([]);
	let loadError = $state('');
	let runsError = $state('');
	let saving = $state(false);
	let running = $state(false);

	let nextRun = $state<string | null>(null);
	let pollTimer: ReturnType<typeof setTimeout> | undefined;
	let destroyed = false;
	const busy = $derived(running || runs.some((run) => run.status === 'running'));

	const pad = (value: number) => String(value).padStart(2, '0');

	function apply(data: any) {
		form = {
			enabled: Boolean(data.enabled),
			timezone: data.timezone ?? 'UTC',
			retention_count: data.retention_count ?? 7,
			destination: data.destination ?? 'local'
		};
		nextRun = data.next_run_at ?? null;
		time = `${pad(data.hour ?? 3)}:${pad(data.minute ?? 0)}`;
		if (data.destinations_available?.length) destinations = data.destinations_available;
	}

	async function loadRuns() {
		clearTimeout(pollTimer);
		runsError = '';
		try {
			const data = await api('/api/backups/runs');
			const wasRunning = runs.some((run) => run.status === 'running');
			runs = Array.isArray(data) ? data : (data?.runs ?? []);
			const stillRunning = runs.some((run) => run.status === 'running');
			// Backups run in the background, so poll until none is running.
			if (stillRunning && !destroyed) pollTimer = setTimeout(loadRuns, 3000);
			else if (wasRunning) onran();
		} catch (error) {
			runsError = errorText(error);
		}
	}

	async function load() {
		loadError = '';
		loadRuns();
		try {
			apply(await api('/api/backups/schedule'));
		} catch (error) {
			loadError = errorText(error);
		}
	}

	async function save(event: SubmitEvent) {
		event.preventDefault();
		if (!form) return;
		saving = true;
		const [hour, minute] = time.split(':').map(Number);
		try {
			const data = await api('/api/backups/schedule', 'PUT', { ...form, hour, minute });
			if (data?.destination) apply(data);
			toast.success('Backup schedule saved');
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			saving = false;
		}
	}

	async function runNow() {
		running = true;
		try {
			// 202 when started; 409 (thrown, with the server's message) if one is already running.
			await api('/api/backups/schedule/run', 'POST');
			toast.success('Backup started. It runs in the background.');
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			await loadRuns();
			running = false;
		}
	}

	onMount(load);
	onDestroy(() => {
		destroyed = true;
		clearTimeout(pollTimer);
	});
</script>

<section class="space-y-3 border-t pt-4">
	<div>
		<h4 class="text-sm font-semibold">Scheduled backups</h4>
		<p class="mt-1 text-xs text-muted-foreground">Back up every day and keep the latest copies.</p>
	</div>

	{#if loadError}
		<p class="text-sm text-destructive" role="alert">{loadError}</p>
		<Button size="sm" variant="outline" onclick={load}>Try again</Button>
	{:else if !form}
		<p class="flex items-center text-sm text-muted-foreground">
			<Loader2 class="mr-2 h-4 w-4 animate-spin" />Loading schedule…
		</p>
	{:else}
		<form class="space-y-3 rounded-md border bg-background p-3 sm:p-4" onsubmit={save}>
			<label class="flex items-center gap-2 text-sm font-medium">
				<input type="checkbox" bind:checked={form.enabled} class="h-4 w-4 accent-primary" />
				Back up on a schedule
			</label>
			<div class="grid gap-3 sm:grid-cols-3">
				<div class="space-y-1.5">
					<label for="backup-time" class="text-sm font-medium">Time</label>
					<Input id="backup-time" type="time" required bind:value={time} />
				</div>
				<div class="space-y-1.5">
					<label for="backup-keep" class="text-sm font-medium">Keep last</label>
					<Input id="backup-keep" type="number" min="1" max="365" required bind:value={form.retention_count} />
				</div>
				<div class="space-y-1.5">
					<label for="backup-destination" class="text-sm font-medium">Destination</label>
					<select id="backup-destination" bind:value={form.destination} class={fieldClass}>
						{#each destinations as destination (destination)}
							<option value={destination}>{destinationLabels[destination] ?? destination}</option>
						{/each}
					</select>
				</div>
			</div>
			<TimezonePicker
				id="backup-timezone"
				value={form.timezone}
				showDetectedHint={false}
				disabled={saving}
				onChange={(timezone) => {
					if (form) form.timezone = timezone;
				}}
			/>
			<div class="flex flex-wrap gap-2">
				<Button type="submit" size="sm" disabled={saving}>{saving ? 'Saving…' : 'Save schedule'}</Button>
				<Button size="sm" variant="outline" disabled={busy || saving} onclick={runNow}>
					{#if busy}<Loader2 class="h-4 w-4 animate-spin" />{/if}
					Run now
				</Button>
			</div>
			{#if form.enabled && nextRun}
				<p class="text-xs text-muted-foreground">Next run: {formatTime(nextRun)}</p>
			{/if}
		</form>
	{/if}

	<div class="space-y-2">
		<h5 class="text-sm font-medium">Recent runs</h5>
		{#if runsError}
			<p class="text-sm text-destructive" role="alert">{runsError}</p>
		{:else if !runs.length}
			<p class="text-sm text-muted-foreground">No runs yet.</p>
		{:else}
			<ul class="max-h-52 space-y-2 overflow-y-auto">
				{#each runs.slice(0, 10) as run, index (run.id ?? index)}
					<li class="rounded-md border p-2 text-xs">
						<p class="flex justify-between gap-2">
							<span class="text-muted-foreground">{formatTime(run.started_at)}</span>
							<span class={run.status === 'failed' ? 'text-destructive' : ''}>
								{run.status === 'success' ? 'Succeeded' : run.status === 'failed' ? 'Failed' : 'Running'}
							</span>
						</p>
						{#if run.error}<p class="break-words text-destructive">{run.error}</p>{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</div>
</section>
