import { chmod } from 'node:fs/promises';
import path from 'node:path';
import { AUTH_DIR } from './auth';
import { readJsonFile, writeJsonAtomic } from './moonshine-paths';

/**
 * Multi-admin management. The built-in teacher account (ADMIN_EMAIL) is always an
 * admin and can never be removed or disallowed; extra admins live in a plain JSON
 * array of normalized lowercase emails at AUTH_DIR/admins.json (mode 0600).
 * A missing file means no extra admins.
 */

/** The teacher account that is always a built-in, permanent admin. */
export const ADMIN_EMAIL = 'bmull@warriorlife.net';

const ADMINS_FILE = path.join(AUTH_DIR, 'admins.json');

/**
 * Normalize and validate an admin email: trimmed, lowercased, a single @, non-empty
 * local part, domain exactly warriorlife.net, no whitespace, at most 254 chars.
 * Returns the normalized email, or null when invalid.
 */
export function normalizeAdminEmail(input: unknown): string | null {
	if (typeof input !== 'string') return null;
	const email = input.trim().toLowerCase();
	if (!email || email.length > 254) return null;
	if (/\s/.test(email)) return null;
	const parts = email.split('@');
	if (parts.length !== 2) return null;
	const [local, domain] = parts;
	if (!local || domain !== 'warriorlife.net') return null;
	return email;
}

async function loadExtraAdmins(): Promise<string[]> {
	const raw = await readJsonFile<unknown>(ADMINS_FILE, []);
	if (!Array.isArray(raw)) return [];
	const out: string[] = [];
	for (const entry of raw) {
		const email = normalizeAdminEmail(entry);
		// The built-in admin is never stored; skip duplicates defensively.
		if (email && email !== ADMIN_EMAIL && !out.includes(email)) out.push(email);
	}
	return out;
}

async function saveExtraAdmins(emails: string[]): Promise<void> {
	await writeJsonAtomic(ADMINS_FILE, emails);
	await chmod(ADMINS_FILE, 0o600);
}

/** Every admin email: the built-in account first, then the extras. */
export async function listAdmins(): Promise<string[]> {
	return [ADMIN_EMAIL, ...(await loadExtraAdmins())];
}

/** True when the email is the built-in admin or a stored extra admin. */
export async function isAnyAdminEmail(email: string | null | undefined): Promise<boolean> {
	if (typeof email !== 'string') return false;
	const normalized = email.trim().toLowerCase();
	if (normalized === ADMIN_EMAIL) return true;
	return (await loadExtraAdmins()).includes(normalized);
}

export type AddAdminResult = 'ok' | 'already' | 'permanent';

/**
 * Add an extra admin. The email must already be normalized (see normalizeAdminEmail).
 * 'ok' = newly stored, 'already' = was already an extra admin, 'permanent' = the
 * built-in account (already an admin, never stored).
 */
export async function addAdmin(email: string): Promise<AddAdminResult> {
	if (email === ADMIN_EMAIL) return 'permanent';
	const extras = await loadExtraAdmins();
	if (extras.includes(email)) return 'already';
	extras.push(email);
	await saveExtraAdmins(extras);
	return 'ok';
}

export type RemoveAdminResult = 'ok' | 'permanent' | 'not-found';

/** Remove an extra admin. The built-in account can never be removed. */
export async function removeAdmin(email: string): Promise<RemoveAdminResult> {
	if (email === ADMIN_EMAIL) return 'permanent';
	const extras = await loadExtraAdmins();
	const index = extras.indexOf(email);
	if (index === -1) return 'not-found';
	extras.splice(index, 1);
	await saveExtraAdmins(extras);
	return 'ok';
}