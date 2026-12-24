<script lang="ts" module>
	export interface AiProvider {
		id: string;
		name: string;
		api_key: boolean;
		login: 'device' | 'paste' | null;
		login_label: string | null;
		classifier: string[];
		chat: string[];
		connected: 'api_key' | 'oauth' | 'server' | null;
		needs_login: boolean;
	}
</script>

<script lang="ts">
	import { onDestroy } from 'svelte';
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Input from '$lib/components/ui/input/index.svelte';
	import { api, errorText } from './api.ts';

	interface Login {
		id: string;
		provider: string;
		state: 'pending' | 'done' | 'error';
		url?: string;
		code?: string;
		message?: string;
	}

	let { providers, onchange }: { providers: AiProvider[]; onchange: () => Promise<void> } = $props();

	let open = $state('');
	let apiKey = $state('');
	let busy = $state(false);
	let login = $state<Login | null>(null);
	let pasted = $state('');
	let loginError = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	const connectedLabels = { api_key: 'API key', oauth: 'Signed in', server: 'Server key' };

	function uses(provider: AiProvider) {
		if (!provider.classifier.length) return 'Writing only';
		return provider.chat.length ? 'Filtering and writing' : 'Filtering only';
	}

	function stopLogin() {
		clearTimeout(timer);
		if (login?.state === 'pending') api(`/api/ai/logins/${login.id}`, 'DELETE').catch(() => {});
		login = null;
		pasted = '';
		loginError = '';
	}

	function toggle(id: string) {
		stopLogin();
		apiKey = '';
		open = open === id ? '' : id;
	}

	async function run(action: () => Promise<void>) {
		busy = true;
		try {
			await action();
		} catch (error) {
			toast.error(errorText(error));
		} finally {
			busy = false;
		}
	}

	async function connected(provider: AiProvider) {
		toast.success(`${provider.name} connected`);
		toggle(provider.id);
		await onchange();
	}

	const saveKey = (event: SubmitEvent, provider: AiProvider) => {
		event.preventDefault();
		return run(async () => {
			await api(`/api/ai/providers/${provider.id}`, 'PUT', { api_key: apiKey.trim() });
			await connected(provider);
		});
	};

	const disconnect = (provider: AiProvider) =>
		run(async () => {
			await api(`/api/ai/providers/${provider.id}`, 'DELETE');
			toast.success(`${provider.name} disconnected`);
			await onchange();
		});

	async function show(view: Login, provider: AiProvider) {
		login = view;
		if (view.state === 'done') await connected(provider);
		else if (view.state === 'error') {
			loginError = view.message ?? 'The sign-in failed. Try again.';
			login = null;
			pasted = '';
		} else schedule(provider);
	}

	const signIn = (provider: AiProvider) => {
		stopLogin();
		return run(async () => show(await api(`/api/ai/providers/${provider.id}/login`, 'POST'), provider));
	};

	function schedule(provider: AiProvider) {
		clearTimeout(timer);
		timer = setTimeout(() => poll(provider), 3000);
	}

	async function poll(provider: AiProvider, value?: string) {
		const id = login?.id;
		if (!id) return;
		clearTimeout(timer);
		if (value) busy = true;
		try {
			const view = await api<Login>(`/api/ai/logins/${id}`, 'POST', { value });
			if (login?.id === id) await show(view, provider);
		} catch (error) {
			if (login?.id === id) {
				login = null;
				loginError = errorText(error);
			}
		} finally {
			if (value) busy = false;
		}
	}

	onDestroy(stopLogin);
</script>

<div class="space-y-3 rounded-lg border bg-background p-3 sm:p-4">
	<div>
		<h4 class="text-sm font-semibold">Providers</h4>
		<p class="text-xs text-muted-foreground">Sign in with a plan you already pay for, or add an API key.</p>
	</div>
	<ul class="divide-y">
		{#each providers as provider (provider.id)}
			<li class="space-y-3 py-2.5">
				<div class="flex flex-wrap items-center gap-2">
					<div class="min-w-0 flex-1">
						<p class="text-sm font-medium">
							{provider.name}
							{#if provider.needs_login}
								<span class="ml-1 inline-block whitespace-nowrap rounded bg-amber-500/10 px-1.5 py-0.5 text-xs">Connect again</span>
							{:else if provider.connected}
								<span class="ml-1 inline-block whitespace-nowrap rounded bg-green-500/10 px-1.5 py-0.5 text-xs"
									>{connectedLabels[provider.connected]}</span
								>
							{/if}
						</p>
						<p class="text-xs text-muted-foreground">{uses(provider)}</p>
					</div>
					{#if provider.connected === 'api_key' || provider.connected === 'oauth'}
						<Button size="sm" variant="ghost" disabled={busy} onclick={() => disconnect(provider)}
							>Disconnect</Button
						>
					{/if}
					<Button
						size="sm"
						variant="outline"
						aria-expanded={open === provider.id}
						aria-label={`${open === provider.id ? 'Close' : provider.connected ? 'Change' : 'Connect'} ${provider.name}`}
						onclick={() => toggle(provider.id)}
						>{open === provider.id ? 'Close' : provider.connected ? 'Change' : 'Connect'}</Button
					>
				</div>

				{#if open === provider.id}
					<div class="space-y-3 rounded-md bg-muted/50 p-3">
						{#if provider.login}
							{#if login}
								<ol class="list-decimal space-y-2 pl-5 text-sm">
									<li>
										<a
											class="font-medium underline"
											href={login.url?.startsWith('https://') ? login.url : undefined}
											target="_blank"
											rel="noopener noreferrer">Open the {provider.name} sign-in page</a
										>
									</li>
									{#if login.code}
										<li>
											Enter this code:
											<code class="rounded bg-background px-2 py-1 font-mono text-base select-all">{login.code}</code>
										</li>
										<li>Come back here. This page updates by itself.</li>
									{:else}
										<li>
											After you approve, the browser may land on a page that does not load. That is expected.
											Copy its full address.
										</li>
										<li>
											<label for={`ai-paste-${provider.id}`}>Paste the address here:</label>
											<div class="mt-1 flex gap-2">
												<Input
													id={`ai-paste-${provider.id}`}
													autocomplete="off"
													placeholder="http://127.0.0.1…"
													bind:value={pasted}
												/>
												<Button
													size="sm"
													disabled={busy || !pasted.trim()}
													onclick={() => poll(provider, pasted.trim())}>Finish</Button
												>
											</div>
										</li>
									{/if}
								</ol>
								<Button size="sm" variant="ghost" onclick={stopLogin}>Cancel sign-in</Button>
							{:else}
								<Button size="sm" disabled={busy} onclick={() => signIn(provider)}
									>{busy ? 'Starting…' : provider.login_label}</Button
								>
								{#if loginError}<p class="text-sm text-destructive" role="alert">{loginError}</p>{/if}
								{#if provider.id === 'openai'}
									<p class="text-xs text-muted-foreground">
										A ChatGPT plan can write but not filter. Filtering with OpenAI needs an API key.
									</p>
								{/if}
							{/if}
						{/if}
						{#if provider.api_key && !login}
							<form class="space-y-1.5" onsubmit={(event) => saveKey(event, provider)}>
								<label for={`ai-key-${provider.id}`} class="text-sm font-medium"
									>{provider.login ? 'Or use an API key' : 'API key'}</label
								>
								<div class="flex gap-2">
									<Input
										id={`ai-key-${provider.id}`}
										type="password"
										autocomplete="new-password"
										placeholder="Paste a key"
										bind:value={apiKey}
									/>
									<Button type="submit" size="sm" disabled={busy || !apiKey.trim()}>Save</Button>
								</div>
							</form>
						{/if}
					</div>
				{/if}
			</li>
		{/each}
	</ul>
</div>
