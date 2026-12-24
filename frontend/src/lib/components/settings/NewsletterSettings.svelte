<script lang="ts">
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { Loader2, Pencil, Plus, Trash2 } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import { api, errorText, fieldClass, formatTime } from './api.ts';

	let { categories = [] }: { categories?: { id: number; name: string }[] } = $props();

	let inboxes = $state<any[]>([]);
	let loading = $state(true);
	let loadError = $state('');
	let saving = $state(false);
	let busyId = $state<number | null>(null);
	let editingId = $state<number | 'new' | null>(null);
	const empty = () => ({
		name: '',
		imap_host: '',
		imap_port: 993,
		username: '',
		password: '',
		folder: 'INBOX',
		category_id: null as number | null,
		enabled: true
	});
	let form = $state(empty());

	async function load() {
		loadError = '';
		try {
			const data = await api('/api/newsletters');
			inboxes = Array.isArray(data) ? data : (data?.items ?? []);
		} catch (error) {
			loadError = errorText(error);
		} finally {
			loading = false;
		}
	}

	function edit(inbox?: any) {
		editingId = inbox?.id ?? 'new';
		form = empty();
		if (inbox) {
			for (const key of Object.keys(form) as (keyof typeof form)[]) {
				if (key !== 'password' && inbox[key] !== undefined) (form as any)[key] = inbox[key];
			}
		}
	}

	async function save(event: SubmitEvent) {
		event.preventDefault();
		saving = true;
		const body: Record<string, unknown> = { ...form };
		// An empty password on edit keeps the saved one.
		if (editingId !== 'new' && !form.password) delete body.password;
		try {
			if (editingId === 'new') await api('/api/newsletters', 'POST', body);
			else await api(`/api/newsletters/${editingId}`, 'PUT', body);
			toast.success('Inbox saved');
			editingId = null;
			form = empty();
			await load();
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			saving = false;
		}
	}

	async function check(id: number) {
		busyId = id;
		try {
			const result = await api(`/api/newsletters/${id}/check`, 'POST');
			if (result?.error) toast.error(String(result.error));
			else toast.success('Inbox checked');
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			await load();
			busyId = null;
		}
	}

	async function remove(inbox: any) {
		if (!confirm(`Delete the inbox "${inbox.name}"?`)) return;
		busyId = inbox.id;
		try {
			await api(`/api/newsletters/${inbox.id}`, 'DELETE');
			toast.success('Inbox deleted');
			if (editingId === inbox.id) editingId = null;
			await load();
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			busyId = null;
		}
	}

	onMount(load);
</script>

<section class="mt-6 space-y-3 border-t pt-4">
	<div class="flex flex-wrap items-start justify-between gap-2">
		<div>
			<h4 class="text-sm font-semibold">Newsletters</h4>
			<p class="text-xs text-muted-foreground">
				Read newsletters from an email inbox. Each sender becomes a feed.
			</p>
		</div>
		<Button size="sm" variant="outline" onclick={() => edit()} disabled={saving}>
			<Plus class="h-4 w-4" />Add inbox
		</Button>
	</div>

	{#if loading}
		<p class="flex items-center text-sm text-muted-foreground">
			<Loader2 class="mr-2 h-4 w-4 animate-spin" />Loading inboxes…
		</p>
	{:else if loadError}
		<p class="text-sm text-destructive" role="alert">{loadError}</p>
		<Button size="sm" variant="outline" onclick={load}>Try again</Button>
	{:else if !inboxes.length && editingId === null}
		<p class="rounded-md border border-dashed p-4 text-center text-sm text-muted-foreground">
			No inboxes yet.
		</p>
	{/if}

	{#each inboxes as inbox (inbox.id)}
		<div class="flex flex-col gap-2 rounded-md border bg-background p-3 sm:flex-row sm:items-center">
			<div class="min-w-0 flex-1">
				<p class="truncate text-sm font-medium">
					{inbox.name}{inbox.enabled === false ? ' (off)' : ''}
				</p>
				<p class="text-xs break-all text-muted-foreground">{inbox.username} · {inbox.imap_host}</p>
				<p class="text-xs text-muted-foreground">Last check: {formatTime(inbox.last_checked_at)}</p>
				{#if inbox.last_error}
					<p class="text-xs break-words text-destructive">{inbox.last_error}</p>
				{/if}
			</div>
			<div class="flex items-center gap-1">
				<Button size="sm" variant="outline" disabled={busyId !== null} onclick={() => check(inbox.id)}>
					{#if busyId === inbox.id}<Loader2 class="h-4 w-4 animate-spin" />{/if}
					Check now
				</Button>
				<Button size="icon-sm" variant="ghost" aria-label="Edit {inbox.name}" onclick={() => edit(inbox)}>
					<Pencil class="h-4 w-4" />
				</Button>
				<Button
					size="icon-sm"
					variant="ghost"
					aria-label="Delete {inbox.name}"
					disabled={busyId !== null}
					onclick={() => remove(inbox)}
				>
					<Trash2 class="h-4 w-4" />
				</Button>
			</div>
		</div>
	{/each}

	{#if editingId !== null}
		<form class="space-y-3 rounded-md border bg-background p-3 sm:p-4" onsubmit={save}>
			<h5 class="text-sm font-medium">{editingId === 'new' ? 'Add inbox' : 'Edit inbox'}</h5>
			<div class="grid gap-3 sm:grid-cols-2">
				<div class="space-y-1.5">
					<label for="nl-name" class="text-sm font-medium">Name</label>
					<Input id="nl-name" required bind:value={form.name} />
				</div>
				<div class="space-y-1.5">
					<label for="nl-host" class="text-sm font-medium">IMAP host</label>
					<Input id="nl-host" required placeholder="imap.example.com" bind:value={form.imap_host} />
				</div>
				<div class="space-y-1.5">
					<label for="nl-port" class="text-sm font-medium">Port</label>
					<Input id="nl-port" type="number" min="1" max="65535" required bind:value={form.imap_port} />
				</div>
				<div class="space-y-1.5">
					<label for="nl-user" class="text-sm font-medium">Username</label>
					<Input id="nl-user" required autocomplete="off" bind:value={form.username} />
				</div>
				<div class="space-y-1.5">
					<label for="nl-password" class="text-sm font-medium">App password</label>
					<Input
						id="nl-password"
						type="password"
						autocomplete="new-password"
						required={editingId === 'new'}
						placeholder={editingId === 'new' ? '' : 'Leave empty to keep it'}
						bind:value={form.password}
					/>
				</div>
				<div class="space-y-1.5">
					<label for="nl-folder" class="text-sm font-medium">Folder</label>
					<Input id="nl-folder" required bind:value={form.folder} />
				</div>
				<div class="space-y-1.5">
					<label for="nl-category" class="text-sm font-medium">Category</label>
					<select id="nl-category" bind:value={form.category_id} class={fieldClass}>
						<option value={null}>No category</option>
						{#each categories as category (category.id)}
							<option value={category.id}>{category.name}</option>
						{/each}
					</select>
				</div>
				<label class="flex items-center gap-2 self-end pb-2 text-sm">
					<input type="checkbox" bind:checked={form.enabled} class="h-4 w-4 accent-primary" />
					Check this inbox
				</label>
			</div>
			<div class="flex gap-2">
				<Button type="submit" size="sm" disabled={saving}>{saving ? 'Saving…' : 'Save'}</Button>
				<Button size="sm" variant="ghost" disabled={saving} onclick={() => (editingId = null)}>
					Cancel
				</Button>
			</div>
		</form>
	{/if}
</section>
