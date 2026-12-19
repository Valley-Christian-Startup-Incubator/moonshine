import { error } from '@sveltejs/kit';
import type { PageServerLoad } from './$types';
import { getAdminEmail } from '$lib/server/admin';
import { ADMIN_EMAIL, listAdmins } from '$lib/server/admins';
import { listUsers } from '$lib/server/users';
import { listJobs } from '$lib/server/queue';
import { listAccountViews } from '$lib/server/google-accounts';
import { JOB_TYPE_LABELS } from '$lib/types';

export const load: PageServerLoad = async ({ locals }) => {
	// Admin = a signed-in Google session for the built-in or an extra admin. Everyone else gets 403.
	const adminEmail = await getAdminEmail(locals.user);
	if (!adminEmail) {
		throw error(403, 'Forbidden');
	}
	const jobs = (await listJobs()).map((j) => ({
		id: j.id,
		owner: j.ownerName ?? '(none)',
		type: JOB_TYPE_LABELS[j.type] ?? j.type,
		status: j.status,
		pending: j.pendingAction ?? null,
		submittedAt: j.submittedAt,
		ollamaTag: j.ollamaTag ?? null
	}));
	return {
		users: await listUsers(),
		jobs,
		students: await listAccountViews(),
		admins: (await listAdmins()).map((email) => ({ email, permanent: email === ADMIN_EMAIL })),
		adminEmail
	};
};