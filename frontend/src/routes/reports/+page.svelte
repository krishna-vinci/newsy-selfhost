<script lang="ts">
	import type { PageData } from './$types.js';
	import { goto, invalidateAll } from '$app/navigation';
	import { FileText, Download, Trash2, Plus, Clock } from '@lucide/svelte';
	import { toast } from 'svelte-sonner';
	import Button from '$lib/components/ui/button/index.svelte';
	import Badge from '$lib/components/ui/badge/index.svelte';
	import Card from '$lib/components/ui/card/index.svelte';
	import * as Table from '$lib/components/ui/table/index.ts';
	import * as Switch from '$lib/components/ui/switch/index.ts';
	import Separator from '$lib/components/ui/separator/index.svelte';
	import * as Sidebar from '$lib/components/ui/sidebar/index.js';
	import FeedSidebar from '$lib/components/FeedSidebar.svelte';

	import ScheduleDialog from './ScheduleDialog.svelte';
	import { api, WEEKDAYS, type Named, type Run, type Schedule } from './types.js';

	let { data }: { data: PageData } = $props();

	type ReportFile = {
		filename: string;
		file_size: number;
		generated_at: string;
		category: string;
		report_type: string;
		path: string;
	};

	// State
	let schedules = $state<Schedule[]>(data.schedules || []);
	let files = $state<ReportFile[]>(data.files || []);
	let runs = $state<Run[]>(data.runs || []);
	let dialogOpen = $state(false);
	let editing = $state<Schedule | null>(null);

	function openDialog(schedule: Schedule | null) {
		editing = schedule;
		dialogOpen = true;
	}

	function scheduleTitle(schedule: Schedule): string {
		const names = [
			...data.categories.filter((c: Named) => schedule.category_ids.includes(c.id)),
			...data.searches.filter((s: Named) => schedule.saved_search_ids.includes(s.id))
		].map((item: Named) => item.name);
		return schedule.name || names.join(', ') || schedule.category;
	}

	function formatDate(value: string | null): string {
		if (!value) return '—';
		return new Date(value).toLocaleString(undefined, {
			timeZone: data.timezone,
			dateStyle: 'medium',
			timeStyle: 'short'
		});
	}

	async function runNow(schedule: Schedule) {
		try {
			await api(`/api/reports/schedules/${schedule.id}/run`, 'POST');
			toast.success('Report started');
			await invalidateAll();
		} catch (error) {
			toast.error(error instanceof Error ? error.message : 'Failed to start report');
		}
	}

	// Poll while something is generating.
	$effect(() => {
		if (!runs.some((run) => run.status === 'running')) return;
		const timer = setTimeout(invalidateAll, 3000);
		return () => clearTimeout(timer);
	});

	// Functions
	async function toggleSchedule(schedule: Schedule) {
		const previousEnabled = schedule.enabled;
		schedule.enabled = !schedule.enabled;

		try {
			const response = await fetch(`/api/reports/schedules/${schedule.id}`, {
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ enabled: schedule.enabled })
			});

			if (!response.ok) {
				throw new Error('Failed to update schedule');
			}

			toast.success(schedule.enabled ? 'Schedule enabled' : 'Schedule disabled');
			await invalidateAll();
		} catch (error) {
			schedule.enabled = previousEnabled;
			console.error('Error toggling schedule:', error);
			toast.error('Failed to update schedule');
		}
	}

	async function deleteSchedule(scheduleId: number) {
		if (!confirm('Are you sure you want to delete this schedule?')) {
			return;
		}

		try {
			const response = await fetch(`/api/reports/schedules/${scheduleId}`, {
				method: 'DELETE'
			});

			if (!response.ok) {
				throw new Error('Failed to delete schedule');
			}

			schedules = schedules.filter((s) => s.id !== scheduleId);
			toast.success('Schedule deleted successfully');
		} catch (error) {
			console.error('Error deleting schedule:', error);
			toast.error('Failed to delete schedule');
		}
	}

	async function downloadReport(filename: string) {
		try {
			const response = await fetch(`/api/reports/download/${encodeURIComponent(filename)}`);

			if (!response.ok) {
				throw new Error('Failed to download report');
			}

			const blob = await response.blob();
			const url = window.URL.createObjectURL(blob);
			const a = document.createElement('a');
			a.href = url;
			a.download = filename;
			document.body.appendChild(a);
			a.click();
			window.URL.revokeObjectURL(url);
			document.body.removeChild(a);

			toast.success('Report downloaded successfully');
		} catch (error) {
			console.error('Error downloading report:', error);
			toast.error('Failed to download report');
		}
	}

	function openFeedsForCategory(category: string) {
		goto(`/feeds?category=${encodeURIComponent(category)}`);
	}

	function openFeed(feedUrl: string) {
		goto(`/feeds?feed_url=${encodeURIComponent(feedUrl)}`);
	}

	function formatFileSize(bytes: number): string {
		if (bytes < 1024) return bytes + ' B';
		if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
		return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
	}

	// Reactive data updates
	$effect(() => {
		schedules = data.schedules || [];
		files = data.files || [];
		runs = data.runs || [];
	});
</script>

<Sidebar.Provider class="h-full">
	<div class="flex h-full w-full">
		<!-- Sidebar -->
		<FeedSidebar
			selectedCategory="all"
			onCategorySelect={openFeedsForCategory}
			onFeedSelect={openFeed}
			onconfigchanged={async () => await invalidateAll()}
		/>

		<!-- Main Content -->
		<Sidebar.Inset class="h-full">
			<div class="h-full w-full overflow-auto">
				<div class="px-4 py-4 sm:px-6 sm:py-6 md:px-8 md:py-8">
					<!-- Header -->
					<div class="mb-6 flex flex-wrap items-center justify-between gap-3 md:mb-8">
						<div class="flex items-center gap-2">
							<Sidebar.Trigger />
							<h1 class="text-xl font-bold sm:text-2xl">Reports Dashboard</h1>
						</div>
					</div>

					<div class="grid gap-6 md:gap-8">
						<!-- Schedule Manager Section -->
						<Card class="p-4 sm:p-6">
							<div
								class="mb-6 flex flex-col items-start justify-between gap-3 sm:flex-row sm:items-center"
							>
								<div>
									<h2 class="text-xl font-semibold">Report Schedules</h2>
									<p class="text-sm text-muted-foreground">
										Manage automated daily and weekly reports
									</p>
								</div>
								<Button onclick={() => openDialog(null)} class="w-full sm:w-auto">
									<Plus class="mr-2 size-4" />
									New Schedule
								</Button>
							</div>
							<Separator class="mb-6" />

							{#if schedules.length === 0}
								<div class="flex flex-col items-center justify-center py-12 text-center">
									<Clock class="mb-4 size-16 text-muted-foreground" />
									<p class="text-lg text-muted-foreground">No schedules configured</p>
									<p class="text-sm text-muted-foreground">
										Create a schedule to automatically generate reports
									</p>
									<Button variant="outline" class="mt-4" onclick={() => openDialog(null)}>
										<Plus class="mr-2 size-4" />
										Create Your First Schedule
									</Button>
								</div>
							{:else}
								<ul class="divide-y">
									{#each schedules as schedule (schedule.id)}
										<li class="flex flex-col gap-3 py-3 sm:flex-row sm:items-center">
											<div class="min-w-0 flex-1">
												<p class="truncate font-medium">{scheduleTitle(schedule)}</p>
												<p class="text-sm text-muted-foreground">
													{schedule.schedule_type === 'daily'
														? 'Daily'
														: `Every ${WEEKDAYS[schedule.weekday]}`} at
													{String(schedule.schedule_hour).padStart(2, '0')}:{String(
														schedule.schedule_minute
													).padStart(2, '0')} ({data.timezone})
												</p>
												<p class="text-sm text-muted-foreground">
													Next run: {schedule.enabled ? formatDate(schedule.next_run_at) : 'paused'}
												</p>
											</div>
											<div class="flex flex-wrap items-center gap-2">
												<Switch.Switch
													checked={schedule.enabled}
													onCheckedChange={() => toggleSchedule(schedule)}
												/>
												<Button variant="outline" size="sm" onclick={() => runNow(schedule)}>
													Run now
												</Button>
												<Button variant="outline" size="sm" onclick={() => openDialog(schedule)}>
													Edit
												</Button>
												<Button
													variant="ghost"
													size="icon"
													aria-label="Delete schedule"
													onclick={() => deleteSchedule(schedule.id)}
												>
													<Trash2 class="size-4" />
												</Button>
											</div>
										</li>
									{/each}
								</ul>
							{/if}
						</Card>

						<Card class="p-4 sm:p-6">
							<h2 class="mb-4 text-xl font-semibold">Run history</h2>
							{#if runs.length === 0}
								<p class="text-sm text-muted-foreground">No runs yet</p>
							{:else}
								<ul class="max-h-96 divide-y overflow-y-auto">
									{#each runs as run (run.id)}
										{@const schedule = schedules.find((s) => s.id === run.schedule_id)}
										<li class="flex flex-wrap items-center gap-2 py-2 text-sm">
											<Badge variant={run.status === 'failed' ? 'destructive' : 'outline'}>
												{run.status}
											</Badge>
											<span class="min-w-0 flex-1 truncate">
												{schedule ? scheduleTitle(schedule) : 'Report'}
											</span>
											<span class="text-muted-foreground">
												{formatDate(run.started_at)} · {run.trigger}
												{#if run.article_count !== null}· {run.article_count} articles{/if}
											</span>
											{#if run.error}
												<span class="w-full text-destructive">{run.error}</span>
											{/if}
										</li>
									{/each}
								</ul>
							{/if}
						</Card>

						<!-- Generated Reports Section -->
						<Card class="p-4 sm:p-6">
							<div class="mb-6">
								<h2 class="text-xl font-semibold">Generated Reports</h2>
								<p class="text-sm text-muted-foreground">Download your markdown reports</p>
							</div>
							<Separator class="mb-6" />

							{#if files.length === 0}
								<div class="flex flex-col items-center justify-center py-12 text-center">
									<FileText class="mb-4 size-16 text-muted-foreground" />
									<p class="text-lg text-muted-foreground">No reports generated yet</p>
									<p class="text-sm text-muted-foreground">
										Generate reports from the Feeds page or wait for scheduled reports
									</p>
								</div>
							{:else}
								<div class="-mx-4 overflow-x-auto sm:mx-0">
									<Table.Root>
										<Table.Header>
											<Table.Row>
												<Table.Head>Category</Table.Head>
												<Table.Head>Type</Table.Head>
												<Table.Head>Generated</Table.Head>
												<Table.Head>Size</Table.Head>
												<Table.Head class="text-right">Actions</Table.Head>
											</Table.Row>
										</Table.Header>
										<Table.Body>
											{#each files as file (file.filename)}
																								<Table.Row>
													<Table.Cell class="font-medium">{file.category.replace(/_/g, ' ')}</Table.Cell>
													<Table.Cell>
														<Badge variant="outline">{file.report_type}</Badge>
													</Table.Cell>
													<Table.Cell class="text-sm text-muted-foreground">
														{file.generated_at.replace('_', ' ')}
													</Table.Cell>
													<Table.Cell class="text-sm text-muted-foreground">
														{formatFileSize(file.file_size)}
													</Table.Cell>
													<Table.Cell class="text-right">
														<Button
															variant="ghost"
															size="sm"
															onclick={() => downloadReport(file.filename)}
														>
															<Download class="mr-2 size-4" />
															Download
														</Button>
													</Table.Cell>
												</Table.Row>
											{/each}
										</Table.Body>
									</Table.Root>
								</div>
							{/if}
						</Card>
					</div>
				</div>
			</div>
		</Sidebar.Inset>
	</div>
</Sidebar.Provider>

<ScheduleDialog
	bind:open={dialogOpen}
	schedule={editing}
	categories={data.categories}
	searches={data.searches}
	timezone={data.timezone}
	onsaved={invalidateAll}
/>
