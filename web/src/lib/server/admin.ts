import { createHash, timingSafeEqual } from 'node:crypto';
import { ADMIN_PASSWORD, ADMIN_SESSION_COOKIE } from './env';
import { getAccount, isAdminEmail } from './google-accounts';

type Cookies = {
	get(name: string): string | undefined;
	set(name: string, value: string, opts: { path: string; httpOnly: boolean; sameSite: 'strict'; secure: boolean; maxAge: number }): void;
	delete(name: string, opts: { path: string }): void;
};

const token = () => createHash('sha256').update(`moonshine-admin:${ADMIN_PASSWORD}`).digest('hex');

function same(a: string, b: string): boolean {
	const x = Buffer.from(a);
	const y = Buffer.from(b);
	return x.length === y.length && timingSafeEqual(x, y);
}

export function isAdmin(cookies: Pick<Cookies, 'get'>): boolean {
	const v = cookies.get(ADMIN_SESSION_COOKIE);
	return Boolean(ADMIN_PASSWORD) && typeof v === 'string' && same(v, token());
}

export function checkAdminPassword(password: unknown): boolean {
	if (!ADMIN_PASSWORD || typeof password !== 'string') return false;
	const a = createHash('sha256').update(password).digest();
	const b = createHash('sha256').update(ADMIN_PASSWORD).digest();
	return timingSafeEqual(a, b);
}

export function setAdminSession(cookies: Cookies, secure: boolean): void {
	cookies.set(ADMIN_SESSION_COOKIE, token(), { path: '/', httpOnly: true, sameSite: 'strict', secure, maxAge: 60 * 60 * 4 });
}

export function clearAdminSession(cookies: Pick<Cookies, 'delete'>): void {
	cookies.delete(ADMIN_SESSION_COOKIE, { path: '/' });
}

/**
 * Admin access for /admin pages and admin endpoints: the existing admin-password
 * cookie, OR a signed-in Google session whose decrypted email is the admin account.
 */
export async function hasAdminAccess(
	cookies: Pick<Cookies, 'get'>,
	user: { google?: string } | null | undefined
): Promise<boolean> {
	if (isAdmin(cookies)) return true;
	if (user?.google) {
		const acct = await getAccount(user.google);
		if (isAdminEmail(acct?.email)) return true;
	}
	return false;
}
