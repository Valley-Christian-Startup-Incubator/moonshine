import type { LayoutServerLoad } from './$types';
import { hasAdminAccess } from '$lib/server/admin';

export const load: LayoutServerLoad = async ({ locals }) => ({
	user: locals.user,
	userName: locals.userName,
	isAdmin: await hasAdminAccess(locals.user)
});