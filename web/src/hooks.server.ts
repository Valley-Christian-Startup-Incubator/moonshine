import { json, redirect, type Handle } from '@sveltejs/kit';
import { getUserFromSession, WEB_SESSION_COOKIE } from '$lib/server/auth';
import { getCurrentUserName } from '$lib/server/users';
import { isAccessDisabled } from '$lib/server/google-accounts';

const PUBLIC_PATHS = new Set([
	'/login',
	'/favicon.svg',
	'/auth/google',
	'/auth/google/callback'
]);

/** Paths that stay reachable even when a student's access has been disabled. */
function alwaysAllowed(pathname: string): boolean {
	return (
		pathname === '/logout' ||
		pathname === '/healthz' ||
		pathname === '/login' ||
		pathname.startsWith('/auth/') ||
		pathname === '/_app' ||
		pathname.startsWith('/_app/')
	);
}

/** Paths a signed-in person may use before picking a name. */
function allowedWithoutName(pathname: string): boolean {
	return (
		pathname === '/welcome' ||
		pathname === '/logout' ||
		pathname.startsWith('/api/') ||
		pathname === '/admin' ||
		pathname.startsWith('/admin/')
	);
}

const ACCESS_DISABLED_MESSAGE = 'Access disabled — contact your teacher.';

/** JSON endpoints under /api/ and /admin/ answer 403 with JSON; pages get a polite HTML page. */
function isJsonEndpoint(pathname: string): boolean {
	return pathname.startsWith('/api/') || pathname.startsWith('/admin/');
}

const DISABLED_PAGE = `<!doctype html>
<html lang="en">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" /><title>Access disabled — Moonshine</title></head>
<body style="font-family: system-ui, sans-serif; display: flex; min-height: 100vh; align-items: center; justify-content: center; background: #18181b; color: #e4e4e7;">
	<main style="max-width: 26rem; text-align: center; padding: 2rem;">
		<h1 style="font-size: 1.25rem; margin: 0 0 0.75rem;">Access disabled</h1>
		<p style="margin: 0; color: #a1a1aa;">Access disabled — contact your teacher.</p>
		<form method="post" action="/logout" style="margin: 1.5rem 0 0;"><button type="submit" style="background: none; border: none; padding: 0; font: inherit; color: #7dd3fc; cursor: pointer; text-decoration: underline;">Sign out</button></form>
	</main>
</body>
</html>`;

export const handle: Handle = async ({ event, resolve }) => {
	const { pathname, search } = event.url;
	const user = await getUserFromSession(event.cookies.get(WEB_SESSION_COOKIE));
	event.locals.user = user;
	event.locals.userName = user ? await getCurrentUserName(event.cookies) : null;

	const isPublic =
		PUBLIC_PATHS.has(pathname) || pathname === '/_app' || pathname.startsWith('/_app/');
	if (!isPublic && !user) {
		redirect(303, `/login?next=${encodeURIComponent(`${pathname}${search}`)}`);
	}
	if (user?.google && !alwaysAllowed(pathname) && (await isAccessDisabled(user.google))) {
		return isJsonEndpoint(pathname)
			? json({ error: ACCESS_DISABLED_MESSAGE }, { status: 403 })
			: new Response(DISABLED_PAGE, {
					status: 403,
					headers: { 'Content-Type': 'text/html; charset=utf-8' }
				});
	}
	if (user && !event.locals.userName && !isPublic && !allowedWithoutName(pathname)) {
		redirect(303, `/welcome?next=${encodeURIComponent(`${pathname}${search}`)}`);
	}

	return resolve(event);
};
