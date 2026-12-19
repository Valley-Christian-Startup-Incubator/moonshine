import { getAccount } from './google-accounts';
import { isAnyAdminEmail } from './admins';

/**
 * Admin access for /admin pages and admin endpoints: a signed-in Google session whose
 * decrypted account email is the built-in admin (bmull@warriorlife.net) or any extra
 * admin listed in AUTH_DIR/admins.json. There is no admin-password fallback.
 */
export async function hasAdminAccess(user: { google?: string } | null | undefined): Promise<boolean> {
	return (await getAdminEmail(user)) !== null;
}

/** The signed-in admin's account email, or null when the session is not an admin. */
export async function getAdminEmail(
	user: { google?: string } | null | undefined
): Promise<string | null> {
	if (!user?.google) return null;
	const acct = await getAccount(user.google);
	if (!acct?.email) return null;
	return (await isAnyAdminEmail(acct.email)) ? acct.email.trim().toLowerCase() : null;
}