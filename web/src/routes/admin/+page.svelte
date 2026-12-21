<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { pushToast } from '$lib/toast.svelte';
	import type { PageData } from './$types';

	let { data }: { data: PageData } = $props();

	type Preview = { name: string; jobs: number; activeJobs: number; resultFolders: number; ollamaModels: string[] };
	let dialog: HTMLDialogElement | undefined = $state();
	let preview = $state<Preview | null>(null);
	let confirmed = $state(false);
	let busy = $state(false);

	async function openDelete(name: string) {
		preview = null;
		confirmed = false;
		dialog?.showModal();
		const res = await fetch(`/admin/delete-user?name=${encodeURIComponent(name)}`);
		const d = await res.json();
		if (!res.ok) {
			dialog?.close();
			pushToast(d.error ?? 'Could not load details.', 'error');
			return;
		}
		preview = d;
	}

	type AdminJob = PageData['jobs'][number];
	type AdminStudent = PageData['students'][number];
	let jobDialog: HTMLDialogElement | undefined = $state();
	let jobToDelete = $state<AdminJob | null>(null);
	let jobConfirmed = $state(false);
	const canDeleteJob = (j: AdminJob) => ['completed', 'failed', 'cancelled'].includes(j.status) && !j.pending;

	let pausing = $state<string | null>(null);
	async function pauseJob(j: AdminJob) {
		if (pausing) return;
		pausing = j.id;
		try {
			const res = await fetch('/admin/pause-job', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ id: j.id })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Pause failed');
			pushToast(`Pausing job ${j.id}.`, 'success');
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			pausing = null;
		}
	}

	let toggling = $state<string | null>(null);
	async function toggleAccess(s: AdminStudent) {
		if (toggling) return;
		toggling = s.uuid;
		try {
			const res = await fetch('/admin/student-access', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ uuid: s.uuid, allowed: !s.allowed })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Could not update access.');
			pushToast(`${d.allowed ? 'Allowed' : 'Disallowed'} access for ${s.email ?? s.uuid}.`, 'success');
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			toggling = null;
		}
	}

	let newAdminEmail = $state('');
	let addingAdmin = $state(false);
	let removingAdmin = $state<string | null>(null);

	const isValidAdminEmail = (value: string) => {
		const email = value.trim().toLowerCase();
		if (!email || email.length > 254 || /\s/.test(email)) return false;
		const parts = email.split('@');
		return parts.length === 2 && parts[0].length > 0 && parts[1] === 'warriorlife.net';
	};

	async function addAdminAccount() {
		if (addingAdmin) return;
		const email = newAdminEmail.trim().toLowerCase();
		if (!isValidAdminEmail(email)) {
			pushToast('Enter a valid @warriorlife.net email address.', 'error');
			return;
		}
		addingAdmin = true;
		try {
			const res = await fetch('/admin/admins', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ email })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Could not add admin.');
			pushToast(d.permanent ? `${email} is the permanent admin.` : `${email} is now an admin.`, 'success');
			newAdminEmail = '';
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			addingAdmin = false;
		}
	}

	async function removeAdminAccount(email: string) {
		if (removingAdmin) return;
		removingAdmin = email;
		try {
			const res = await fetch('/admin/admins', {
				method: 'DELETE',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ email })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Could not remove admin.');
			pushToast(`Removed admin ${email}.`, 'success');
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			removingAdmin = null;
		}
	}

	function openJobDelete(j: AdminJob) {
		jobToDelete = j;
		jobConfirmed = false;
		jobDialog?.showModal();
	}

	async function doJobDelete() {
		if (!jobToDelete || !jobConfirmed) return;
		busy = true;
		try {
			const res = await fetch('/admin/delete-job', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ id: jobToDelete.id })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Delete failed');
			pushToast(
				`Deleted job ${d.id}: ${d.ollamaModelsDeleted.length} Ollama model(s), ${d.logScrub?.linesRemoved ?? 0} log line(s).` +
					(d.ollamaModelsFailed.length ? ` Could not delete: ${d.ollamaModelsFailed.join(', ')}` : '')
			);
			jobDialog?.close();
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			busy = false;
		}
	}

	async function doDelete() {
		if (!preview || !confirmed) return;
		busy = true;
		try {
			const res = await fetch('/admin/delete-user', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ name: preview.name })
			});
			const d = await res.json();
			if (!res.ok || !d.ok) throw new Error(d.error ?? 'Delete failed');
			pushToast(
				`Deleted ${d.name}: ${d.jobsPurged} job(s), ${d.ollamaModelsDeleted.length} Ollama model(s), ${d.logScrub?.linesRemoved ?? 0} log line(s).` +
					(d.ollamaModelsFailed.length ? ` Could not delete: ${d.ollamaModelsFailed.join(', ')}` : '')
			);
			dialog?.close();
			await invalidateAll();
		} catch (e) {
			pushToast(e instanceof Error ? e.message : String(e), 'error');
		} finally {
			busy = false;
		}
	}
</script>

<svelte:head><title>Admin — Moonshine</title><meta name="robots" content="noindex" /></svelte:head>

<div class="flex items-center justify-between">
	<h1 class="text-xl font-semibold text-zinc-100">Admin: names</h1>
</div>
<p class="mt-2 text-sm text-zinc-400">Deleting a name also deletes everything that person made: jobs, result files and their Ollama models, and removes log lines that mention them.</p>
<div class="card mt-4 divide-y divide-border-subtle">
	{#each data.users as u (u.name)}
		<div class="flex items-center justify-between px-4 py-3">
			<div>
				<p class="text-sm text-zinc-100">{u.name}</p>
				<p class="text-xs text-zinc-500">added {new Date(u.createdAt).toLocaleDateString()}</p>
			</div>
			<button class="btn-danger" onclick={() => openDelete(u.name)}>Delete</button>
		</div>
	{:else}
		<p class="px-4 py-6 text-sm text-zinc-500">No names yet.</p>
	{/each}
</div>

<h2 class="mt-8 text-lg font-semibold text-zinc-100" id="admin-students">Admin: registered students</h2>
<p class="mt-1 text-sm text-zinc-400">
	Every Google sign-in account. Disallowing a student blocks their access to Moonshine until it is allowed again.
</p>
<div class="card mt-3 overflow-x-auto">
	<table class="w-full text-left text-sm">
		<thead class="text-xs uppercase text-zinc-500">
			<tr><th class="px-4 py-2">Email</th><th class="px-4 py-2">Linked name</th><th class="px-4 py-2">Registered</th><th class="px-4 py-2">Access</th><th class="px-4 py-2 text-right">Allow</th></tr>
		</thead>
		<tbody class="divide-y divide-border-subtle">
			{#each data.students as s (s.uuid)}
				<tr>
					<td class="px-4 py-2 text-zinc-200">{s.email ?? '(unknown)'}</td>
					<td class="px-4 py-2 text-zinc-300">{s.name ?? '(none)'}</td>
					<td class="px-4 py-2 text-zinc-400">{new Date(s.createdAt).toLocaleString()}</td>
					<td class="px-4 py-2">
						<span class="text-xs {s.allowed ? 'text-emerald-300' : 'text-red-300'}">{s.allowed ? 'Allowed' : 'Disallowed'}</span>
					</td>
					<td class="px-4 py-2 text-right">
						<button
							type="button"
							role="switch"
							aria-checked={s.allowed}
							aria-label="{s.allowed ? 'Disallow' : 'Allow'} access for {s.email ?? s.uuid}"
							disabled={toggling !== null}
							onclick={() => toggleAccess(s)}
							class="relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-40
								{s.allowed ? 'bg-emerald-600' : 'bg-zinc-700'}"
						>
							<span class="inline-block h-4 w-4 transform rounded-full bg-white transition-transform {s.allowed ? 'translate-x-6' : 'translate-x-1'}"></span>
						</button>
					</td>
				</tr>
			{:else}
				<tr><td colspan="5" class="px-4 py-6 text-sm text-zinc-500">No registered students.</td></tr>
			{/each}
		</tbody>
	</table>
</div>

<h2 class="mt-8 text-lg font-semibold text-zinc-100" id="admin-admins">Admin: admins</h2>
<p class="mt-1 text-sm text-zinc-400">
	Admins can manage this page and never lose access. The built-in teacher account is permanent; extra admins must be
	@warriorlife.net addresses.
</p>
<div class="card mt-3 divide-y divide-border-subtle">
	{#each data.admins as a (a.email)}
		<div class="flex items-center justify-between px-4 py-3">
			<div>
				<p class="text-sm text-zinc-100">{a.email}</p>
				<p class="text-xs text-zinc-500">{a.permanent ? 'Permanent' : 'Extra admin'}</p>
			</div>
			{#if a.permanent}
				<span class="text-xs text-zinc-500">Permanent</span>
			{:else if a.email === data.adminEmail}
				<span class="text-xs text-zinc-500">you</span>
			{:else}
				<button
					class="btn-danger px-2 py-1 text-xs"
					disabled={removingAdmin !== null}
					onclick={() => removeAdminAccount(a.email)}
					aria-label="Remove admin {a.email}"
				>Remove</button>
			{/if}
		</div>
	{/each}
</div>
<div class="mt-3 flex items-center gap-2">
	<input
		class="input"
		type="email"
		placeholder="name@warriorlife.net"
		aria-label="New admin email"
		bind:value={newAdminEmail}
		onkeydown={(e) => { if (e.key === 'Enter') addAdminAccount(); }}
	/>
	<button class="btn-secondary" onclick={addAdminAccount} disabled={addingAdmin}>
		{addingAdmin ? 'Adding…' : 'Add admin'}
	</button>
</div>

<h2 class="mt-8 text-lg font-semibold text-zinc-100" id="admin-jobs">Admin: jobs</h2>
<p class="mt-1 text-sm text-zinc-400">
	Delete any single job, whoever owns it: its files, downloads and Ollama model are removed, and log lines about it are
	scrubbed. Queued, running or paused jobs must be cancelled first.
</p>
<div class="card mt-3 overflow-x-auto">
	<table class="w-full text-left text-sm">
		<thead class="text-xs uppercase text-zinc-500">
			<tr><th class="px-4 py-2">Job</th><th class="px-4 py-2">Owner</th><th class="px-4 py-2">Type</th><th class="px-4 py-2">Status</th><th class="px-4 py-2">Submitted</th><th class="px-4 py-2"></th></tr>
		</thead>
		<tbody class="divide-y divide-border-subtle">
			{#each data.jobs as j (j.id)}
				<tr>
					<td class="px-4 py-2 font-mono text-xs"><a class="text-sky-300 hover:underline" href="/jobs/{j.id}">{j.id}</a></td>
					<td class="px-4 py-2 text-zinc-200">{j.owner}</td>
					<td class="px-4 py-2 text-zinc-300">{j.type}</td>
					<td class="px-4 py-2 text-zinc-400">{j.status}{j.pending ? ` (${j.pending}…)` : ''}</td>
					<td class="px-4 py-2 text-zinc-400">{new Date(j.submittedAt).toLocaleString()}</td>
					<td class="px-4 py-2 text-right">
						{#if j.status === 'running' && !j.pending}
							<button class="btn-secondary px-2 py-1 text-xs mr-2" disabled={pausing !== null} onclick={() => pauseJob(j)} aria-label="Admin pause job {j.id}">{pausing === j.id ? 'Pausing…' : 'Pause'}</button>
						{/if}
						{#if canDeleteJob(j)}
							<button class="btn-danger px-2 py-1 text-xs" onclick={() => openJobDelete(j)} aria-label="Admin delete job {j.id}">Delete</button>
						{:else}
							<span class="text-xs text-zinc-500">cancel first</span>
						{/if}
					</td>
				</tr>
			{:else}
				<tr><td colspan="6" class="px-4 py-6 text-sm text-zinc-500">No jobs.</td></tr>
			{/each}
		</tbody>
	</table>
</div>

<dialog bind:this={jobDialog} class="w-full max-w-md rounded-lg border border-red-900 bg-bg-elevated p-0 text-zinc-200 backdrop:bg-black/70">
	<div class="p-5">
		{#if jobToDelete}
			<h2 class="text-lg font-semibold text-red-300">Delete job {jobToDelete.id}?</h2>
			<p class="mt-2 text-sm text-zinc-300">
				{jobToDelete.type} job by <strong>{jobToDelete.owner}</strong>, {jobToDelete.status}. This permanently deletes the job,
				its result files and downloads{jobToDelete.ollamaTag ? `, and its Ollama model ${jobToDelete.ollamaTag}` : ''}, and removes
				log lines about it. This cannot be undone.
			</p>
			<label class="mt-4 flex items-center gap-2 text-sm text-zinc-200">
				<input type="checkbox" bind:checked={jobConfirmed} /> Yes, delete job {jobToDelete.id}
			</label>
		{/if}
		<div class="mt-5 flex justify-end gap-2">
			<button class="btn-secondary" onclick={() => jobDialog?.close()} disabled={busy}>Keep</button>
			<button class="inline-flex items-center rounded-md bg-red-700 px-4 py-2 text-sm font-medium text-white hover:bg-red-600 disabled:opacity-40" onclick={doJobDelete} disabled={!jobToDelete || !jobConfirmed || busy}>
				{busy ? 'Deleting…' : 'Delete permanently'}
			</button>
		</div>
	</div>
</dialog>

<dialog bind:this={dialog} class="w-full max-w-md rounded-lg border border-red-900 bg-bg-elevated p-0 text-zinc-200 backdrop:bg-black/70">
	<div class="p-5">
		{#if !preview}
			<p class="text-sm text-zinc-400">Loading…</p>
		{:else}
			<h2 class="text-lg font-semibold text-red-300">Delete "{preview.name}"?</h2>
			<p class="mt-2 text-sm text-zinc-300">This permanently deletes:</p>
			<ul class="mt-2 list-disc space-y-1 pl-5 text-sm text-zinc-300">
				<li>the name <strong>{preview.name}</strong></li>
				<li><strong>{preview.jobs}</strong> job(s){preview.activeJobs ? `, including ${preview.activeJobs} queued, running or paused (they will be cancelled first)` : ''}</li>
				<li><strong>{preview.resultFolders}</strong> result folder(s) (questions, adapters, reports, fused models)</li>
				<li>
					<strong>{preview.ollamaModels.length}</strong> Ollama model(s){preview.ollamaModels.length ? ':' : ''}
					{#if preview.ollamaModels.length}
						<ul class="mt-1 pl-2 font-mono text-xs text-zinc-400">
							{#each preview.ollamaModels as t (t)}<li>{t}</li>{/each}
						</ul>
					{/if}
				</li>
			</ul>
			<p class="mt-3 text-sm text-zinc-400">This cannot be undone. Base models are never touched.</p>
			<label class="mt-4 flex items-center gap-2 text-sm text-zinc-200">
				<input type="checkbox" bind:checked={confirmed} /> Yes, delete {preview.name} and everything listed above
			</label>
		{/if}
		<div class="mt-5 flex justify-end gap-2">
			<button class="btn-secondary" onclick={() => dialog?.close()} disabled={busy}>Keep</button>
			<button class="inline-flex items-center rounded-md bg-red-700 px-4 py-2 text-sm font-medium text-white hover:bg-red-600 disabled:opacity-40" onclick={doDelete} disabled={!preview || !confirmed || busy}>
				{busy ? 'Deleting…' : 'Delete permanently'}
			</button>
		</div>
	</div>
</dialog>