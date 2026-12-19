import type { LayoutServerLoad } from './$types';
import { hasAdminAccess } from '$lib/server/admin';

export const load: LayoutServerLoad = async ({ locals, cookies }) => ({
	user: locals.user,
	userName: locals.userName,
	isAdmin: await hasAdminAccess(cookies, locals.user)
});