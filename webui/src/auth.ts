/**
 * Bootstrap of the admin-page authentication.
 *
 * Token mode: the launcher opens `http://127.0.0.1:<port>#<token>`. The fragment is
 * moved into sessionStorage and removed from the address bar with replaceState, so the
 * token never stays in a history entry, is never rendered and is only sent as a Bearer header.
 * Basic mode: the browser's HTTP Basic credentials are used; no bearer is sent.
 */

export type AuthMode = 'basic' | 'token';

export interface AuthState {
  mode: AuthMode;
  token?: string;
}

const STORAGE_KEY = 'why-not-ask-bot-token';
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;

let current: AuthState = { mode: 'basic' };

function metaContent(name: string): string | null {
  const content = document.querySelector(`meta[name="${name}"]`)?.getAttribute('content')?.trim();
  return content ? content : null;
}

function readStoredToken(): string | undefined {
  try {
    const value = window.sessionStorage.getItem(STORAGE_KEY);
    return value && TOKEN_PATTERN.test(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

/** Runs once before React renders; decides the auth mode from the server-rendered meta tag. */
export function bootstrapAuth(): AuthState {
  if (metaContent('bridge-auth') !== 'basic') {
    const fragment = window.location.hash.slice(1);
    if (TOKEN_PATTERN.test(fragment)) {
      try {
        window.sessionStorage.setItem(STORAGE_KEY, fragment);
      } catch {
        // Storage may be disabled; the token then only lives for this page load.
      }
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
      current = { mode: 'token', token: fragment };
      return current;
    }
    current = { mode: 'token', token: readStoredToken() };
    return current;
  }
  try {
    window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Ignore storage failures; basic auth does not need the token.
  }
  current = { mode: 'basic' };
  return current;
}

export function getAuthState(): AuthState {
  return current;
}

/**
 * Nonce the server expects on dynamically inserted <style> elements (CSP).
 * Taken verbatim from the meta tag: the browser only compares it with the CSP header, and React
 * writes it through an attribute so it cannot break out of the markup.
 */
export function readCspNonce(): string | undefined {
  return metaContent('bridge-csp-nonce') ?? undefined;
}
