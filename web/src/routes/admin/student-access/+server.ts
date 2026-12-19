import { json, type RequestHandler } from '@sveltejs/kit';
import { hasAdminAccess } from '$lib/server/admin';
import { setAllowed } from '$lib/server/google-accounts';

/** POST {uuid, allowed} -> set a registered student's access flag. Admin session required. */
export const POST: RequestHandler = async ({ request, cookies, locals }) => {
	if (!(await hasAdminAccess(cookies, locals.user))) return json({ error: 'Not authorized.' }, { status: 403 });
	const body = (await request.json().catch(() => ({}))) as { uuid?: unknown; allowed?: unknown };
	if (typeof body.uuid !== 'string' || !body.uuid) return json({ error: 'uuid required.' }, { status: 400 });
	if (typeof body.allowed !== 'boolean') return json({ error: 'allowed must be a boolean.' }, { status: 400 });
	const result = await setAllowed(body.uuid, body.allowed);
	if (result === 'not-found') return json({ error: 'No such account.' }, { status: 404 });
	if (result === 'admin') return json({ error: 'The admin account cannot be disallowed.' }, { status: 400 });
	return json({ ok: true, uuid: body.uuid, allowed: body.allowed });
};