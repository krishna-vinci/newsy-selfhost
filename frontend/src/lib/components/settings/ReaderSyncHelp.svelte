<script lang="ts">
	import { onMount } from 'svelte';
	import { Copy } from '@lucide/svelte';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import { copyToClipboard } from '$lib/utils/clipboard.ts';

	let { username = '' }: { username?: string } = $props();

	let serverUrl = $state('');
	onMount(() => {
		serverUrl = `${window.location.origin}/api/greader`;
	});
</script>

<section class="space-y-3 rounded-lg border bg-background p-3 sm:p-4">
	<div>
		<h4 class="text-sm font-semibold">Sync with a reader app</h4>
		<p class="mt-1 text-xs text-muted-foreground">
			In an app that supports the Google Reader API, enter these details. For the password, use an
			API token (create one below).
		</p>
	</div>
	{#each [{ id: 'reader-url', label: 'Server URL', value: serverUrl }, { id: 'reader-user', label: 'Username', value: username }] as field (field.id)}
		<div class="space-y-1.5">
			<label for={field.id} class="text-sm font-medium">{field.label}</label>
			<div class="flex gap-2">
				<Input id={field.id} value={field.value} readonly class="font-mono text-xs" />
				<Button
					variant="outline"
					aria-label="Copy {field.label.toLowerCase()}"
					onclick={() => copyToClipboard(field.value, `${field.label} copied`)}
				>
					<Copy class="h-4 w-4" />Copy
				</Button>
			</div>
		</div>
	{/each}
	<p class="text-xs text-muted-foreground"><strong>Password:</strong> use an API token.</p>
</section>
