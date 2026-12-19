import { json, type RequestHandler } from '@sveltejs/kit';
import { getAdminEmail } from '$lib/server/admin';
import { ADMIN_EMAIL, addAdmin, normalizeAdminEmail, removeAdmin } from '$lib/server/admins';

/**
 * Admin management. POST {email} adds an extra admin (idempotent); POST {email,
 * action: 'remove'} or DELETE {email} removes one. Admin Google session required.
 */

async function handleAdd(body: unknown): Promise<Response> {
	const email = normalizeAdminEmail((body as { email?: unknown } | null)?.email);
	if (!email) return json({ error: 'A valid @warriorlife.net email is required.' }, { status: 400 });
	const result = await addAdmin(email);
	return json({ ok: true, email, added: result === 'ok', permanent: result === 'permanent' });
}

async function handleRemove(body: unknown, adminEmail: string): Promise<Response> {
	const email = normalizeAdminEmail((body as { email?: unknown } | null)?.email);
	if (!email) return json({ error: 'A valid @warriorlife.net email is required.' }, { status: 400 });
	if (email === ADMIN_EMAIL) {
		return json({ error: 'The built-in admin cannot be removed.' }, { status: 400 });
	}
	if (email === adminEmail) {
		return json({ error: 'You cannot remove your own admin access.' }, { status: 400 });
	}
	const result = await removeAdmin(email);
	if (result === 'not-found') return json({ error: 'That email is not an extra admin.' }, { status: 404 });
	return json({ ok: true, email, removed: true });
}

export const POST: RequestHandler = async ({ request, locals }) => {
	const adminEmail = await getAdminEmail(locals.user);
	if (!adminEmail) return json({ error: 'Not authorized.' }, { status: 403 });
	const body = await request.json().catch(() => ({}));
	if ((body as { action?: unknown } | null)?.action === 'remove') return handleRemove(body, adminEmail);
	return handleAdd(body);
};

export const DELETE: RequestHandler = async ({ request, locals }) => {
	const adminEmail = await getAdminEmail(locals.user);
	if (!adminEmail) return json({ error: 'Not authorized.' }, { status: 403 });
	const body = await request.json().catch(() => ({}));
	return handleRemove(body, adminEmail);
};