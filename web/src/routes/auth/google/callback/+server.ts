import { createHash } from 'node:crypto';
import { readFile, unlink } from 'node:fs/promises';
import path from 'node:path';
import { redirect } from '@sveltejs/kit';
import type { RequestHandler } from './$types';
import {
	AUTH_DIR,
	createSession,
	SESSION_MAX_AGE_SECONDS,
	WEB_SESSION_COOKIE
} from '$lib/server/auth';
import { findOrCreateAccount } from '$lib/server/google-accounts';
import { findUser, selectUser } from '$lib/server/users';

const ALLOWED_DOMAIN = 'warriorlife.net';
const DEFAULT_PUBLIC_BASE_URL = 'https://moonshine.valleychristianai.com';
const OAUTH_DIR = path.join(AUTH_DIR, 'oauth');

interface PendingState {
	nonce: string;
	verifier: string;
	next: string;
	expiresAt: number;
}

function publicBaseUrl(): string {
	return (
		process.env.MOONSHINE_PUBLIC_BASE_URL ?? DEFAULT_PUBLIC_BASE_URL
	).replace(/\/+$/, '');
}

function stateFilePath(state: string): string {
	return path.join(OAUTH_DIR, `${createHash('sha256').update(state).digest('hex')}.json`);
}

async function loadPendingState(state: string): Promise<PendingState | null> {
	const filePath = stateFilePath(state);
	let pending: PendingState | null = null;
	try {
		pending = JSON.parse(await readFile(filePath, 'utf8')) as PendingState;
	} catch {
		pending = null;
	}
	// The state is single-use: always delete it, even when validation fails.
	await unlink(filePath).catch(() => undefined);
	if (
		!pending ||
		typeof pending.nonce !== 'string' ||
		typeof pending.verifier !== 'string' ||
		typeof pending.next !== 'string' ||
		typeof pending.expiresAt !== 'number' ||
		pending.expiresAt <= Date.now()
	) {
		return null;
	}
	return pending;
}

function decodeIdTokenClaims(idToken: string): Record<string, unknown> | null {
	try {
		const payload = idToken.split('.')[1];
		if (!payload) return null;
		return JSON.parse(Buffer.from(payload, 'base64url').toString('utf8')) as Record<string, unknown>;
	} catch {
		return null;
	}
}

/** Complete Google sign-in: verify the state, exchange the code, and open a session. */
export const GET: RequestHandler = async ({ url, cookies }) => {
	const state = url.searchParams.get('state');
	const code = url.searchParams.get('code');
	if (!state || !code) {
		redirect(303, '/login?error=expired');
	}

	const pending = await loadPendingState(state);
	if (!pending) {
		redirect(303, '/login?error=expired');
	}

	const clientId = process.env.MOONSHINE_GOOGLE_CLIENT_ID ?? '';
	const clientSecret = process.env.MOONSHINE_GOOGLE_CLIENT_SECRET ?? '';
	const redirectUri = `${publicBaseUrl()}/auth/google/callback`;

	let idToken: string | null = null;
	try {
		const response = await fetch('https://oauth2.googleapis.com/token', {
			method: 'POST',
			headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
			body: new URLSearchParams({
				code,
				client_id: clientId,
				client_secret: clientSecret,
				redirect_uri: redirectUri,
				grant_type: 'authorization_code',
				code_verifier: pending.verifier
			}),
			signal: AbortSignal.timeout(15_000)
		});
		const body = (await response.json()) as { id_token?: unknown };
		if (typeof body.id_token === 'string') {
			idToken = body.id_token;
		}
	} catch {
		idToken = null;
	}
	if (!idToken) {
		redirect(303, '/login?error=expired');
	}

	// The id_token arrives directly from Google over TLS; verify its claims before trusting them.
	const claims = decodeIdTokenClaims(idToken);
	const email = typeof claims?.email === 'string' ? claims.email.trim().toLowerCase() : '';
	const verified =
		claims?.aud === clientId &&
		claims?.nonce === pending.nonce &&
		typeof claims?.iss === 'string' &&
		/^(https:\/\/)?accounts\.google\.com$/.test(claims.iss) &&
		claims?.email_verified === true &&
		email.endsWith(`@${ALLOWED_DOMAIN}`) &&
		claims?.hd === ALLOWED_DOMAIN;
	const sub = typeof claims?.sub === 'string' ? claims.sub : '';
	if (!verified || !sub) {
		redirect(303, '/login?error=domain');
	}

	const acct = await findOrCreateAccount(sub, email);
	const token = await createSession(acct.uuid);
	cookies.set(WEB_SESSION_COOKIE, token, {
		path: '/',
		httpOnly: true,
		sameSite: 'lax',
		secure: url.protocol === 'https:',
		maxAge: SESSION_MAX_AGE_SECONDS
	});

	const next = pending.next;
	if (acct.name && (await findUser(acct.name))) {
		await selectUser(cookies, acct.name, url.protocol === 'https:');
		redirect(303, next);
	}
	redirect(303, `/welcome?next=${encodeURIComponent(next)}`);
};