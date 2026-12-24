<script lang="ts">
	import YoutubeEmbed from '$lib/components/YoutubeEmbed.svelte';
	import { isNewsletter } from './ai.ts';

	let { link, content }: { link: string; content: string } = $props();

	// Email HTML is untrusted: no scripts, no same-origin, links open in a new tab.
	const srcdoc = $derived(
		`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src https: data:; style-src 'unsafe-inline'"><base target="_blank"><style>body{font:16px/1.5 system-ui,sans-serif;margin:12px;background:#fff;color:#111;overflow-wrap:anywhere}img,table{max-width:100%;height:auto}</style>${content}`
	);
</script>

{#if isNewsletter(link)}
	<iframe
		title="Newsletter content"
		sandbox="allow-popups allow-popups-to-escape-sandbox"
		{srcdoc}
		class="h-[60vh] w-full rounded-md border bg-white"
	></iframe>
{:else}
	<YoutubeEmbed htmlContent={content} />
{/if}
