import { createHash, randomBytes } from 'node:crypto';
import { chmod, mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { redirect } from '@sveltejs/kit';
import type { RequestHandler } from './$types';
import { AUTH_DIR, safeNextPath } from '$lib/server/auth';
import { isGoogleConfigured } from '$lib/server/google-accounts';

const ALLOWED_DOMAIN = 'warriorlife.net';
const DEFAULT_PUBLIC_BASE_URL = 'https://moonshine.valleychristianai.com';
const OAUTH_DIR = path.join(AUTH_DIR, 'oauth');
const STATE_TTL_MS = 600_000;

function publicBaseUrl(): string {
	return (
		process.env.MOONSHINE_PUBLIC_BASE_URL ?? DEFAULT_PUBLIC_BASE_URL
	).replace(/\/+$/, '');
}

function stateFilePath(state: string): string {
	return path.join(OAUTH_DIR, `${createHash('sha256').update(state).digest('hex')}.json`);
}

interface PendingState {
	nonce: string;
	verifier: string;
	next: string;
	expiresAt: number;
}

/** Begin Google sign-in: stash the PKCE/OIDC state and bounce to accounts.google.com. */
export const GET: RequestHandler = async ({ url }) => {
	if (!isGoogleConfigured()) {
		redirect(303, '/login');
	}

	const state = randomBytes(18).toString('base64url');
	const nonce = randomBytes(18).toString('base64url');
	const verifier = randomBytes(48).toString('base64url');
	const next = safeNextPath(url.searchParams.get('next'));

	await mkdir(OAUTH_DIR, { recursive: true, mode: 0o700 });
	const filePath = stateFilePath(state);
	await writeFile(
		filePath,
		JSON.stringify({ nonce, verifier, next, expiresAt: Date.now() + STATE_TTL_MS } satisfies PendingState),
		{ mode: 0o600 }
	);
	await chmod(filePath, 0o600);

	const query = new URLSearchParams({
		client_id: process.env.MOONSHINE_GOOGLE_CLIENT_ID ?? '',
		redirect_uri: `${publicBaseUrl()}/auth/google/callback`,
		response_type: 'code',
		scope: 'openid email profile',
		state,
		nonce,
		code_challenge: createHash('sha256').update(verifier).digest('base64url'),
		code_challenge_method: 'S256',
		hd: ALLOWED_DOMAIN,
		prompt: 'select_account'
	});
	redirect(303, `https://accounts.google.com/o/oauth2/v2/auth?${query.toString()}`);
};