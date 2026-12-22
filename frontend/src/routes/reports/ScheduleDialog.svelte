<script lang="ts">
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import * as Dialog from '$lib/components/ui/dialog/index.ts';
	import { api, WEEKDAYS, type Named, type Schedule } from './types.js';

	let {
		open = $bindable(false),
		schedule,
		categories,
		searches,
		timezone,
		onsaved
	}: {
		open?: boolean;
		schedule: Schedule | null;
		categories: Named[];
		searches: Named[];
		timezone: string;
		onsaved: () => Promise<void>;
	} = $props();

	let name = $state('');
	let categoryIds = $state<number[]>([]);
	let searchIds = $state<number[]>([]);
	let type = $state<'daily' | 'weekly'>('daily');
	let weekday = $state(0);
	let time = $state('08:00');
	let briefing = $state(false);
	let telegram = $state(false);
	let push = $state(false);
	let busy = $state(false);
	let preview = $state<string | null>(null);

	const pad = (n: number) => String(n).padStart(2, '0');
	const field = 'h-10 w-full rounded-md border border-input bg-background px-3 text-sm';

	$effect(() => {
		if (!open) return;
		name = schedule?.name ?? '';
		categoryIds = [...(schedule?.category_ids ?? [])];
		searchIds = [...(schedule?.saved_search_ids ?? [])];
		type = schedule?.schedule_type ?? 'daily';
		weekday = schedule?.weekday ?? 0;
		time = schedule ? `${pad(schedule.schedule_hour)}:${pad(schedule.schedule_minute)}` : '08:00';
		briefing = schedule?.ai_briefing ?? false;
		telegram = schedule?.deliver_telegram ?? false;
		push = schedule?.deliver_push ?? false;
		preview = null;
	});

	function payload() {
		const [hour, minute] = time.split(':').map(Number);
		return {
			name: name.trim() || null,
			category_ids: categoryIds,
			saved_search_ids: searchIds,
			schedule_type: type,
			weekday,
			schedule_hour: hour || 0,
			schedule_minute: minute || 0,
			ai_briefing: briefing,
			deliver_telegram: telegram,
			deliver_push: push,
			enabled: schedule?.enabled ?? true
		};
	}

	async function act(action: () => Promise<void>) {
		if (!categoryIds.length && !searchIds.length) {
			toast.error('Select at least one category or saved search');
			return;
		}
		busy = true;
		try {
			await action();
		} catch (error) {
			toast.error(error instanceof Error ? error.message : 'Request failed');
		} finally {
			busy = false;
		}
	}

	const save = () =>
		act(async () => {
			await api(
				schedule ? `/api/reports/schedules/${schedule.id}` : '/api/reports/schedules',
				schedule ? 'PUT' : 'POST',
				payload()
			);
			await onsaved();
			open = false;
			toast.success('Schedule saved');
		});

	const showPreview = () =>
		act(async () => {
			preview = (await api('/api/reports/preview', 'POST', payload())).markdown;
		});
</script>

<Dialog.Root bind:open>
	<Dialog.Content class="max-h-[90vh] max-w-[95vw] overflow-y-auto sm:max-w-lg">
		<Dialog.Header>
			<Dialog.Title>{schedule ? 'Edit' : 'Create'} Report Schedule</Dialog.Title>
			<Dialog.Description>Times are in your timezone ({timezone}).</Dialog.Description>
		</Dialog.Header>

		<div class="grid min-w-0 gap-4">
			<label class="grid gap-2 text-sm font-medium">
				Name (optional)
				<Input bind:value={name} maxlength={100} />
			</label>

			<fieldset class="grid gap-2 text-sm">
				<legend class="mb-2 font-medium">Categories</legend>
				<div class="grid max-h-36 gap-1 overflow-y-auto sm:grid-cols-2">
					{#each categories as category (category.id)}
						<label class="flex items-center gap-2">
							<input type="checkbox" value={category.id} bind:group={categoryIds} />
							<span class="truncate">{category.name}</span>
						</label>
					{/each}
				</div>
			</fieldset>

			{#if searches.length}
				<fieldset class="grid gap-2 text-sm">
					<legend class="mb-2 font-medium">Saved searches</legend>
					<div class="grid max-h-28 gap-1 overflow-y-auto sm:grid-cols-2">
						{#each searches as search (search.id)}
							<label class="flex items-center gap-2">
								<input type="checkbox" value={search.id} bind:group={searchIds} />
								<span class="truncate">{search.name}</span>
							</label>
						{/each}
					</div>
				</fieldset>
			{/if}

			<div class="grid grid-cols-2 gap-3">
				<label class="grid gap-2 text-sm font-medium">
					Frequency
					<select class={field} bind:value={type}>
						<option value="daily">Daily</option>
						<option value="weekly">Weekly</option>
					</select>
				</label>
				<label class="grid gap-2 text-sm font-medium">
					Time
					<input type="time" class={field} bind:value={time} />
				</label>
			</div>

			{#if type === 'weekly'}
				<label class="grid gap-2 text-sm font-medium">
					Day
					<select class={field} bind:value={weekday}>
						{#each WEEKDAYS as day, index (day)}
							<option value={index}>{day}</option>
						{/each}
					</select>
				</label>
			{/if}

			<div class="grid gap-2 text-sm">
				<label class="flex items-center gap-2">
					<input type="checkbox" bind:checked={briefing} /> AI briefing at the top
				</label>
				<label class="flex items-center gap-2">
					<input type="checkbox" bind:checked={telegram} /> Notify on Telegram
				</label>
				<label class="flex items-center gap-2">
					<input type="checkbox" bind:checked={push} /> Send push notification
				</label>
			</div>

			{#if preview !== null}
				<pre
					class="max-h-64 overflow-auto rounded-md border p-3 text-xs break-words whitespace-pre-wrap">{preview}</pre>
			{/if}
		</div>

		<Dialog.Footer>
			<Button variant="outline" onclick={showPreview} disabled={busy}>Preview</Button>
			<Button onclick={save} disabled={busy}>{busy ? 'Working...' : 'Save'}</Button>
		</Dialog.Footer>
	</Dialog.Content>
</Dialog.Root>
