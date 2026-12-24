/**
 * Login session of the admin console.
 *
 * The server issues the access token at POST /api/auth/login. It is kept in localStorage as one JSON
 * record together with its expiry and travels only as a Bearer header (see api.ts); it never appears
 * in a URL. The server alone decides whether a session is still valid: nothing here compares
 * `expires_at` with the device clock.
 *
 * All tabs share the record through the `storage` event, so signing out in one tab closes the
 * console everywhere, and a late 401 for an older token never erases a newer one.
 */

import { useSyncExternalStore } from 'react';
import { isLoginPage, loginLocation, navigate } from './router';

export interface Session {
  token: string;
  /** Unix seconds given by the server; kept for the record, not used for any decision. */
  expiresAt?: number;
}

/** Answer of the login endpoint, `expires_at` in Unix seconds. */
export interface LoginResult {
  access_token: string;
  expires_at?: number;
}

const SESSION_KEY = 'wnab.auth.session';
const USERNAME_KEY = 'wnab.login.username';
const RECORD_LIMIT = 8192;
const USERNAME_LIMIT = 256;

/** Printable ASCII without spaces: always a valid header value. Anything longer or other is not a token. */
const TOKEN_PATTERN = /^[\x21-\x7e]{1,4096}$/;

interface StoredSession {
  access_token: string;
  expires_at?: number;
}

/** True for a value the server may hand out as `access_token`. */
export function isAccessToken(value: unknown): value is string {
  return typeof value === 'string' && TOKEN_PATTERN.test(value);
}

function parseSession(raw: string | null): Session | null {
  if (!raw || raw.length > RECORD_LIMIT) return null;
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof value !== 'object' || value === null) return null;
  const { access_token, expires_at } = value as Partial<StoredSession>;
  if (!isAccessToken(access_token)) return null;
  return { token: access_token, expiresAt: typeof expires_at === 'number' && Number.isFinite(expires_at) ? expires_at : undefined };
}

let cachedRaw: string | null | undefined;
let cachedSession: Session | null = null;

/**
 * The stored session, or null on the login page. localStorage is read on every call, so a change made
 * by another tab counts at once; the object itself only changes when the record does.
 */
export function getSession(): Session | null {
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(SESSION_KEY);
  } catch {
    raw = null;
  }
  if (raw !== cachedRaw) {
    cachedRaw = raw;
    cachedSession = parseSession(raw);
  }
  return cachedSession;
}

const listeners = new Set<() => void>();

function emit(): void {
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  // Another tab signed in or out, or cleared the storage; a page restored from the back/forward cache re-reads too.
  const onStorage = (event: StorageEvent) => {
    if (event.key === SESSION_KEY || event.key === null) listener();
  };
  const onPageShow = (event: PageTransitionEvent) => {
    if (event.persisted) listener();
  };
  window.addEventListener('storage', onStorage);
  window.addEventListener('pageshow', onPageShow);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('storage', onStorage);
    window.removeEventListener('pageshow', onPageShow);
  };
}

/** React binding of the session: null renders the login page, a record renders the console. */
export function useSession(): Session | null {
  return useSyncExternalStore(subscribe, getSession);
}

function write(raw: string | null): boolean {
  try {
    if (raw === null) window.localStorage.removeItem(SESSION_KEY);
    else window.localStorage.setItem(SESSION_KEY, raw);
  } catch {
    return false;
  }
  emit();
  return true;
}

/** Keeps the answer of a successful login. False when the browser refuses to store it. */
export function saveSession(result: LoginResult): boolean {
  const record: StoredSession = { access_token: result.access_token, ...(result.expires_at === undefined ? {} : { expires_at: result.expires_at }) };
  return write(JSON.stringify(record));
}

/**
 * Drops the stored session. With `token`, only when that is still the stored one: a 401 for a request
 * sent before another tab signed in again must not erase that newer session.
 * Returns true when no session remains afterwards.
 */
export function clearSession(token?: string): boolean {
  const current = getSession();
  if (current && (token === undefined || current.token === token)) write(null);
  return getSession() === null;
}

/** To the login page, in place. The current page becomes the return address unless it is the login page or unknown. */
export function redirectToLogin(): void {
  if (isLoginPage()) return;
  navigate(loginLocation(window.location.pathname + window.location.search), { replace: true });
}

/** Username the visitor asked to remember: the username only, never the password. */
export function readRememberedUsername(): string {
  try {
    const value = window.localStorage.getItem(USERNAME_KEY);
    return value && value.length <= USERNAME_LIMIT ? value : '';
  } catch {
    return '';
  }
}

/** Stores the username, or forgets it when null. False when the browser refuses. */
export function rememberUsername(username: string | null): boolean {
  try {
    if (username) window.localStorage.setItem(USERNAME_KEY, username.slice(0, USERNAME_LIMIT));
    else window.localStorage.removeItem(USERNAME_KEY);
    return true;
  } catch {
    return false;
  }
}

/**
 * Nonce the server expects on dynamically inserted <style> elements (CSP).
 * Taken verbatim from the meta tag: the browser only compares it with the CSP header, and React
 * writes it through an attribute so it cannot break out of the markup.
 */
export function readCspNonce(): string | undefined {
  const content = document.querySelector('meta[name="bridge-csp-nonce"]')?.getAttribute('content')?.trim();
  return content ? content : undefined;
}
