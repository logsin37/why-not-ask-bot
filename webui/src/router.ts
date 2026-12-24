/**
 * Minimal history router (no dependency): the known admin paths are pushed with history.pushState
 * and rendered from popstate. List filters live in the query string and are kept with replaceState,
 * so reloading or sharing a URL keeps the view while the back button is not flooded.
 */
import { useCallback, useMemo, useSyncExternalStore } from 'react';

export type RouteName =
  | 'overview'
  | 'bots'
  | 'reviews'
  | 'inbound'
  | 'task-queue'
  | 'sessions'
  | 'im-users'
  | 'attachments'
  | 'system-settings'
  | 'scheduled-tasks'
  | 'configuration-guide'
  | 'models'
  | 'prompts'
  | 'intent-review'
  | 'resources'
  | 'roles'
  | 'login'
  | 'not-found';

/** The one page shown without a session (auth.ts); the server publishes it like the other pages. */
export const LOGIN_PATH = '/login';

export interface Route {
  name: RouteName;
  path: string;
  title: string;
}

const ROUTES: Record<string, RouteName> = {
  '/': 'overview',
  '/bots': 'bots',
  '/reviews': 'reviews',
  '/inbound': 'inbound',
  '/task-queue': 'task-queue',
  '/sessions': 'sessions',
  '/im-users': 'im-users',
  '/attachments': 'attachments',
  '/system-settings': 'system-settings',
  '/scheduled-tasks': 'scheduled-tasks',
  '/configuration-guide': 'configuration-guide',
  '/models': 'models',
  '/prompts': 'prompts',
  '/intent-review': 'intent-review',
  '/resources': 'resources',
  '/roles': 'roles',
  '/login': 'login',
};

const TITLES: Record<RouteName, string> = {
  overview: '总览',
  bots: '机器人管理',
  reviews: '审核记录',
  inbound: '消息入站记录',
  'task-queue': '任务队列',
  sessions: '会话记录',
  'im-users': 'IM 用户',
  attachments: '附件',
  'system-settings': '系统设置',
  'scheduled-tasks': '定时任务记录',
  'configuration-guide': '配置指引',
  models: '模型对接',
  prompts: '提示词',
  'intent-review': '意图审核器',
  resources: '资源',
  roles: '角色',
  login: '登录',
  'not-found': '页面不存在',
};

/** Menu group key of each grouped page; pages left out (overview) sit at the top level. */
export const GROUP_OF: Record<string, string> = {
  '/bots': 'bot',
  '/reviews': 'bot',
  '/inbound': 'bot',
  '/task-queue': 'bot',
  '/sessions': 'bot',
  '/im-users': 'bot',
  '/attachments': 'bot',
  '/system-settings': 'system',
  '/scheduled-tasks': 'system',
  '/configuration-guide': 'system',
  '/models': 'system',
  '/prompts': 'system',
  '/intent-review': 'system',
  '/resources': 'system',
  '/roles': 'system',
};

/** Breadcrumb text of each menu group key (the same keys NavMenu uses). */
export const GROUP_TITLES: Record<string, string> = {
  bot: 'Bot',
  system: '系统管理',
};

export function normalizePath(pathname: string): string {
  let path = pathname.trim();
  try {
    path = decodeURI(path);
  } catch {
    // Malformed escapes: fall back to the raw path.
  }
  if (!path.startsWith('/')) path = `/${path}`;
  if (path.length > 1) path = path.replace(/\/+$/, '');
  return path || '/';
}

export function resolveRoute(pathname: string): Route {
  const path = normalizePath(pathname);
  const name = ROUTES[path] ?? 'not-found';
  return { name, path, title: TITLES[name] };
}

export function isLoginPage(pathname: string = window.location.pathname): boolean {
  return resolveRoute(pathname).name === 'login';
}

/**
 * The `next` of the login page: where to go after signing in. Only a page of this application (with
 * its query) is accepted; another origin, an unknown path or the login page itself gives null, so a
 * crafted link can never send the visitor away.
 */
export function loginReturnPath(value: string | null | undefined): string | null {
  if (!value || value.length > 2000 || !value.startsWith('/') || value.startsWith('//') || /[\\\u0000-\u001f\u007f]/.test(value)) {
    return null;
  }
  const { pathname, search } = splitLocation(value);
  const path = normalizePath(pathname);
  if (path === LOGIN_PATH || !Object.hasOwn(ROUTES, path)) return null;
  return search ? `${path}?${search}` : path;
}

/** Address of the login page, carrying `returnTo` along when it is a page worth coming back to. */
export function loginLocation(returnTo?: string | null): string {
  const target = loginReturnPath(returnTo);
  return target ? `${LOGIN_PATH}?next=${encodeURIComponent(target)}` : LOGIN_PATH;
}

const listeners = new Set<() => void>();

function emit(): void {
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  const onPopState = () => listener();
  window.addEventListener('popstate', onPopState);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('popstate', onPopState);
  };
}

function snapshot(): string {
  return `${window.location.pathname}${window.location.search}`;
}

export function useLocation(): string {
  return useSyncExternalStore(subscribe, snapshot, () => '/');
}

export function navigate(to: string, { replace = false }: { replace?: boolean } = {}): void {
  if (to === snapshot()) return;
  window.history[replace ? 'replaceState' : 'pushState'](window.history.state, '', to);
  emit();
}

function splitLocation(location: string): { pathname: string; search: string } {
  const index = location.indexOf('?');
  return index === -1 ? { pathname: location, search: '' } : { pathname: location.slice(0, index), search: location.slice(index + 1) };
}

export function useRoute(): Route {
  const location = useLocation();
  return useMemo(() => resolveRoute(splitLocation(location).pathname), [location]);
}

export type SearchParams = readonly [URLSearchParams, (changes: Record<string, string | number | null | undefined>) => void];

/** Current query string plus an updater that rewrites it in place (replaceState). */
export function useSearchParams(): SearchParams {
  const location = useLocation();
  const params = useMemo(() => new URLSearchParams(splitLocation(location).search), [location]);
  const update = useCallback((changes: Record<string, string | number | null | undefined>) => {
    const next = new URLSearchParams(window.location.search);
    for (const [key, value] of Object.entries(changes)) {
      if (value === undefined || value === null || value === '') next.delete(key);
      else next.set(key, String(value));
    }
    const query = next.toString();
    window.history.replaceState(window.history.state, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
    emit();
  }, []);
  return [params, update] as const;
}
