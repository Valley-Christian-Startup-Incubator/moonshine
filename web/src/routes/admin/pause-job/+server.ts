import { json, type RequestHandler } from '@sveltejs/kit';
import { hasAdminAccess } from '$lib/server/admin';
import { pauseJob } from '$lib/server/queue';

/** POST {id} -> pause a running job (any owner) through the same control path as the owner pause. Google admin session required. */
export const POST: RequestHandler = async ({ request, locals }) => {
	if (!(await hasAdminAccess(locals.user))) return json({ error: 'Not authorized.' }, { status: 403 });
	const body = (await request.json().catch(() => ({}))) as { id?: unknown };
	if (typeof body.id !== 'string' || !body.id) return json({ error: 'Job id required.' }, { status: 400 });
	try {
		const r = await pauseJob(body.id);
		return r.ok ? json(r) : json({ ok: false, error: r.error }, { status: 409 });
	} catch (e) {
		return json({ ok: false, error: e instanceof Error ? e.message : String(e) }, { status: 409 });
	}
};
