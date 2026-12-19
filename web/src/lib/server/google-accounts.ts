import crypto from 'node:crypto';
import { chmod } from 'node:fs/promises';
import path from 'node:path';
import { AUTH_DIR } from './auth';
import { readJsonFile, writeJsonAtomic } from './moonshine-paths';

/**
 * Google sign-in accounts for students, stored encrypted at rest.
 * Only the sealed sub/email and HMAC blind indexes plus a free-form Moonshine name are kept;
 * nothing else personal is persisted. The key is never logged or printed.
 */

const ACCOUNTS_FILE = path.join(AUTH_DIR, 'google-accounts.json');

export interface GoogleAccountRecord {
	uuid: string;
	/** Sealed Google subject. */
	sub: string;
	/** Blind index of the sub, for lookups. */
	subH: string;
	/** Sealed email address. */
	email: string;
	/** Blind index of the lowercased email. */
	emailH: string;
	name: string | null;
	createdAt: string;
	/** Access flag; missing means allowed (default true). The admin account may not be disallowed. */
	allowed?: boolean;
}

/** The teacher account that is always an admin and may never be disallowed. */
export const ADMIN_EMAIL = 'bmull@warriorlife.net';

/** True when the given email is the admin account (case-insensitive, trimmed). */
export function isAdminEmail(email: string | null | undefined): boolean {
	return typeof email === 'string' && email.trim().toLowerCase() === ADMIN_EMAIL;
}

interface Pii {
	seal(text: string): string;
	blindIndex(value: string): string;
	open(sealed: string): string | null;
}

// ---- PII encryption (aes-256-gcm, "e1:" format, blind index) — ported from ai-lab-one/server.mjs ----
function initPii(keyB64: string | undefined): Pii {
	const k = Buffer.from(String(keyB64 ?? ''), 'base64');
	if (k.length !== 32) throw new Error('PII_KEY missing');
	const enc = crypto.createHmac('sha256', k).update('enc').digest();
	const idx = crypto.createHmac('sha256', k).update('idx').digest();
	return {
		seal(text) {
			if (text == null || String(text).startsWith('e1:')) return text;
			const nonce = crypto.randomBytes(12);
			const c = crypto.createCipheriv('aes-256-gcm', enc, nonce);
			const ct = Buffer.concat([c.update(String(text), 'utf8'), c.final()]);
			return 'e1:' + Buffer.concat([nonce, ct, c.getAuthTag()]).toString('base64');
		},
		blindIndex(value) {
			return crypto.createHmac('sha256', idx).update(String(value).trim().toLowerCase()).digest('hex');
		},
		open(sealed) {
			if (sealed == null || !String(sealed).startsWith('e1:')) return sealed;
			try {
				const raw = Buffer.from(String(sealed).slice(3), 'base64');
				if (raw.length < 29) return null;
				const d = crypto.createDecipheriv('aes-256-gcm', enc, raw.subarray(0, 12));
				d.setAuthTag(raw.subarray(raw.length - 16));
				return Buffer.concat([d.update(raw.subarray(12, raw.length - 16)), d.final()]).toString('utf8');
			} catch {
				return null;
			}
		}
	};
}

let pii: Pii | null = null;

function getPii(): Pii {
	if (!pii) pii = initPii(process.env.MOONSHINE_PII_KEY);
	return pii;
}

/** True when the Google sign-in and PII encryption env vars are all present. */
export function isGoogleConfigured(): boolean {
	return Boolean(
		process.env.MOONSHINE_GOOGLE_CLIENT_ID &&
			process.env.MOONSHINE_GOOGLE_CLIENT_SECRET &&
			process.env.MOONSHINE_PII_KEY
	);
}

async function loadAccounts(): Promise<GoogleAccountRecord[]> {
	return readJsonFile<GoogleAccountRecord[]>(ACCOUNTS_FILE, []);
}

async function saveAccounts(accounts: GoogleAccountRecord[]): Promise<void> {
	await writeJsonAtomic(ACCOUNTS_FILE, accounts);
	await chmod(ACCOUNTS_FILE, 0o600);
}

/** Look up a student by their Google subject; create the record on first sign-in. */
export async function findOrCreateAccount(
	sub: string,
	email: string
): Promise<{ uuid: string; name: string | null }> {
	const p = getPii();
	const accounts = await loadAccounts();
	const subH = p.blindIndex(sub);
	let record = accounts.find((a) => a.subH === subH);
	if (record) {
		record.email = p.seal(email);
		record.emailH = p.blindIndex(email);
		await saveAccounts(accounts);
		return { uuid: record.uuid, name: record.name };
	}
	record = {
		uuid: crypto.randomUUID(),
		sub: p.seal(sub),
		subH,
		email: p.seal(email),
		emailH: p.blindIndex(email),
		name: null,
		createdAt: new Date().toISOString()
	};
	accounts.push(record);
	await saveAccounts(accounts);
	return { uuid: record.uuid, name: record.name };
}

/** Opened view of one account, or null when the uuid is unknown. */
export async function getAccount(
	uuid: string
): Promise<{ uuid: string; email: string | null; name: string | null } | null> {
	const p = getPii();
	const record = (await loadAccounts()).find((a) => a.uuid === uuid);
	if (!record) return null;
	return { uuid: record.uuid, email: p.open(record.email) ?? null, name: record.name };
}

/**
 * Attach a Moonshine name to an account. Succeeds when the name is newly linked or the
 * account is already linked to that name; fails when the account is missing or another
 * account already uses the name (case-insensitive).
 */
export async function linkName(uuid: string, name: string): Promise<boolean> {
	const accounts = await loadAccounts();
	const record = accounts.find((a) => a.uuid === uuid);
	if (!record) return false;
	const wanted = name.trim().toLowerCase();
	if (record.name && record.name.trim().toLowerCase() === wanted) return true;
	if (record.name !== null) return false;
	if (
		accounts.some(
			(a) => a.uuid !== uuid && a.name !== null && a.name.trim().toLowerCase() === wanted
		)
	) {
		return false;
	}
	record.name = name;
	await saveAccounts(accounts);
	return true;
}

/** Resolve a Moonshine name from a Google email (blind index), for ai-lab-two matching. */
export async function findNameByEmail(email: string): Promise<string | null> {
	const p = getPii();
	const record = (await loadAccounts()).find((a) => a.emailH === p.blindIndex(email));
	return record?.name ?? null;
}

/** Opened view of every registered account, for the admin "Registered Students" list. */
export interface GoogleAccountView {
	uuid: string;
	email: string | null;
	name: string | null;
	createdAt: string;
	allowed: boolean;
}

/** All registered Google accounts with decrypted emails, sorted by email. */
export async function listAccountViews(): Promise<GoogleAccountView[]> {
	const p = getPii();
	const accounts = await loadAccounts();
	return accounts
		.map((a) => ({
			uuid: a.uuid,
			email: p.open(a.email) ?? null,
			name: a.name,
			createdAt: a.createdAt,
			allowed: a.allowed !== false
		}))
		.sort((x, y) =>
			(x.email ?? '').localeCompare(y.email ?? '', undefined, { sensitivity: 'base' })
		);
}

export type SetAllowedResult = 'ok' | 'not-found' | 'admin';

/** Set the access flag on one account. Refuses to disallow the admin account itself. */
export async function setAllowed(uuid: string, allowed: boolean): Promise<SetAllowedResult> {
	const p = getPii();
	const accounts = await loadAccounts();
	const record = accounts.find((a) => a.uuid === uuid);
	if (!record) return 'not-found';
	if (!allowed && isAdminEmail(p.open(record.email))) return 'admin';
	record.allowed = allowed;
	await saveAccounts(accounts);
	return 'ok';
}

/**
 * True when a signed-in session's Google account has been disallowed and is not the
 * admin account. Missing records and missing flags are treated as allowed.
 */
export async function isAccessDisabled(uuid: string): Promise<boolean> {
	try {
		const p = getPii();
		const record = (await loadAccounts()).find((a) => a.uuid === uuid);
		if (!record || record.allowed !== false) return false;
		return !isAdminEmail(p.open(record.email));
	} catch {
		return false;
	}
}