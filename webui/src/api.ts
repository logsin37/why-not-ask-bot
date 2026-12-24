import type {
  AccountConfig,
  AccountCreateInput,
  AccountSaved,
  AccountUpdateInput,
  AttachmentFilter,
  AttachmentRow,
  BotDetail,
  BotRow,
  BridgeStatus,
  ChatRoleInput,
  ChatRoleResult,
  ConfigGuideAudience,
  DashboardData,
  ImUserFilter,
  ImUserRow,
  InboundFilter,
  InboundRow,
  IntentReviewerConfig,
  IntentReviewerInput,
  IntentReviewerUpdateInput,
  ListResponse,
  ModelConfig,
  ModelCreateInput,
  ModelUpdateInput,
  Page,
  PromptConfig,
  PromptInput,
  RecordFilters,
  ResourceConfig,
  ResourceInput,
  ResourceList,
  RoleConfig,
  RoleInput,
  ReviewDetail,
  ReviewFilter,
  ReviewRow,
  ScheduledTaskDetail,
  ScheduledTaskRow,
  SessionDetail,
  SessionFilter,
  SessionReviewer,
  SessionRole,
  SessionRow,
  SystemSettings,
  TaskQueueDetail,
  TaskQueueFilter,
  TaskQueueRow,
} from './types';
import { clearSession, getSession, isAccessToken, redirectToLogin, type LoginResult } from './auth';

export interface RequestOptions {
  signal?: AbortSignal;
}

export interface PageQuery {
  page: number;
  page_size: number;
}

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'DELETE';

/** Credentials of the login form, sent as JSON. */
export interface LoginInput {
  username: string;
  password: string;
}

/** Query parameters are any plain object of string / number / boolean / null / undefined values. */

export class ApiError extends Error {
  readonly status: number | null;

  constructor(message: string, status: number | null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

/** Skips null/undefined/blank values; any plain object of primitives is accepted (interfaces included). */
function buildUrl(path: string, query?: object): string {
  const base = `/api${path}`;
  if (!query) return base;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue;
    params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `${base}?${text}` : base;
}

function detailOf(payload: unknown): string {
  if (typeof payload === 'object' && payload !== null && typeof (payload as { error?: unknown }).error === 'string') {
    return (payload as { error: string }).error;
  }
  return '';
}

function describe(status: number, payload: unknown): string {
  const detail = detailOf(payload);
  if (status === 401) return '登录状态无效或已过期，请重新登录。';
  if (status === 403) return '请求被管理后台拒绝（403），请确认访问地址与登录状态。';
  if (status === 404) return detail || '未找到请求的记录或接口（404）。';
  if (status === 405) return detail || '管理后台不支持这个操作（HTTP 405），请确认后端版本是否提供该接口。';
  if (status === 415) return detail || '写请求的正文必须是 JSON（HTTP 415）。';
  return detail || `请求失败（HTTP ${status}）。`;
}

/** GET-only JSON request against the admin API. `signal` cancels the fetch and drops late results. */
export async function request<T>(path: string, { signal, query }: RequestOptions & { query?: object } = {}): Promise<T> {
  const response = await send(path, { signal, query, accept: 'application/json' });
  const payload: unknown = await response.json().catch(() => undefined);
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  return payload as T;
}

/** Authenticated GET for binary content. The browser never loads attachment URLs directly, so the
 *  Bearer token travels in the header and error bodies still arrive as ApiError. */
export async function requestBlob(path: string, options?: RequestOptions): Promise<Blob> {
  const response = await send(path, { ...options, accept: '*/*' });
  const blob = await response.blob();
  if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  return blob;
}

/** Authenticated GET whose success body is plain text (source previews); errors still decode as JSON. */
export async function requestText(path: string, options?: RequestOptions): Promise<string> {
  const response = await send(path, { ...options, accept: 'text/plain' });
  const text = await response.text();
  if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  return text;
}

/**
 * JSON write against the admin API (POST / PUT / DELETE). Resolves with the decoded body, or
 * `undefined` for 204 or an empty body. A failure is an ApiError whose message is the backend's
 * `error` text, so callers can show it as is (for example "still referenced, cannot delete").
 * The backend only accepts `application/json` on writes, so a bodiless POST (restore) still sends it.
 */
export async function mutate<T = undefined>(path: string, method: HttpMethod, body?: unknown, options?: RequestOptions): Promise<T> {
  const json = method === 'DELETE' ? body : body ?? {};
  const response = await send(path, { ...options, accept: 'application/json', method, body: json });
  const text = response.status === 204 ? '' : await response.text();
  if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  if (!text.trim()) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError('管理后台返回了无法解析的响应。', response.status);
  }
}

interface SendOptions extends RequestOptions {
  query?: object;
  accept: string;
  method?: HttpMethod;
  /** JSON request body; when omitted no body and no content type are sent. */
  body?: unknown;
  /** Sign-in request: sent without a session, and a 401 is an ordinary failure instead of the end of a session. */
  anonymous?: boolean;
  /**
   * Sign-out of exactly this session: the token read when the visitor clicked. A session another tab
   * started meanwhile is then neither sent nor, on success, dropped.
   */
  token?: string;
}

/** The token of the stored session; without one the visitor is sent to the login page. */
function currentToken(): string {
  const session = getSession();
  if (!session) {
    redirectToLogin();
    throw new ApiError('请先登录管理台。', 401);
  }
  return session.token;
}

/** A 401 to a protected request: the session that request was sent with is over. */
function endSession(token: string): never {
  const gone = clearSession(token);
  if (gone) redirectToLogin();
  // Still stored: the browser refused to drop it, or another tab signed in again meanwhile.
  const message = gone
    ? '登录状态已失效，请重新登录。'
    : getSession()?.token === token
      ? '登录状态已失效，但浏览器不允许清除本机的登录状态，请清除本站点的数据后重新登录。'
      : '登录状态已在其他标签页更新，请重试。';
  throw new ApiError(message, 401);
}

/**
 * The only place that calls fetch. Every request but the sign-in carries the stored access token as a
 * Bearer header, and that is the only credential: cookies are never sent. Without a token, or when the
 * server answers 401, the visitor moves to the login page; a 403 keeps the session, since it only
 * means the action is not allowed.
 */
async function send(path: string, { signal, query, accept, method = 'GET', body, anonymous = false, token: captured }: SendOptions): Promise<Response> {
  const token = anonymous ? '' : (captured ?? currentToken());
  let response: Response;
  try {
    const headers: Record<string, string> = { Accept: accept };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    // credentials: the session is the Bearer header alone, never a cookie or credentials the browser
    //   kept from an earlier HTTP Basic login.
    // redirect: the admin API never redirects; 'error' keeps a login POST body from following a 307/308.
    response = await fetch(buildUrl(path, query), {
      method,
      headers,
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      credentials: 'omit',
      redirect: 'error',
      cache: 'no-store',
      signal,
    });
  } catch (error) {
    if (signal?.aborted || isAbortError(error)) throw new DOMException('Aborted', 'AbortError');
    // Raised here before anything was sent (a missing session): that is not a connection failure.
    if (error instanceof ApiError) throw error;
    // A refused connection and a rejected redirect both arrive here as a TypeError.
    throw new ApiError('无法访问管理后台：连接失败，或后台返回了意外的重定向。请确认管理服务仍在运行。', null);
  }
  if (response.ok) return response;
  // Before reading the body: the console should close as soon as the server has said the session is over.
  if (!anonymous && response.status === 401) endSession(token);
  const payload: unknown = await response.json().catch(() => undefined);
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  throw new ApiError(describe(response.status, payload), response.status);
}

function segment(id: number | string): string {
  return encodeURIComponent(String(id));
}

const GUIDE_FIELDS = ['markdown', 'content', 'text', 'body'];

/** Free text shown in the console never contains the current access token, whatever the backend sent. */
function redactToken(text: string): string {
  const token = getSession()?.token;
  return token ? text.split(token).join('[已隐藏]') : text;
}

/**
 * Reads one configuration guide (GET /api/config-guide/{audience}). The body is JSON: either a
 * Markdown string or an object with the Markdown under a common field name. A non-JSON body is
 * accepted as plain Markdown, so the page still works if the backend answers `text/plain`.
 * Anything else (including other JSON shapes) is reported as an unusable guide.
 */
async function requestGuide(audience: ConfigGuideAudience, options?: RequestOptions): Promise<string> {
  const response = await send(`/config-guide/${segment(audience)}`, { ...options, accept: 'application/json, text/plain;q=0.9' });
  const body = (await response.text()).trim();
  if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  let markdown = body;
  try {
    const payload: unknown = JSON.parse(body);
    if (typeof payload === 'string') {
      markdown = payload.trim();
    } else if (typeof payload === 'object' && payload !== null && !Array.isArray(payload)) {
      const record = payload as Record<string, unknown>;
      const field = GUIDE_FIELDS.map((name) => record[name]).find((value) => typeof value === 'string' && value.trim());
      markdown = typeof field === 'string' ? field.trim() : '';
    } else {
      markdown = '';
    }
  } catch {
    // Not JSON: keep the body as plain Markdown.
  }
  if (!markdown) throw new ApiError('配置指引内容为空或格式无法识别。', response.status);
  return redactToken(markdown);
}

/**
 * Saves an attachment under its original name through the authenticated API.
 * Shared by the table download icon and the preview drawer.
 */
export async function downloadAttachment(id: number | string, name: string, options?: RequestOptions): Promise<void> {
  const blob = await requestBlob(`/attachments/${segment(id)}/download`, options);
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.rel = 'noopener';
  document.body.appendChild(link);
  link.click();
  link.remove();
  // The download has started; give the browser a moment before the URL disappears.
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const api = {
  /**
   * POST /api/auth/login: the one request made without a session. A wrong account or password is an
   * ordinary ApiError (401) for the login page to show; the answer is the access token with its
   * expiry (Unix seconds), which only the server enforces.
   */
  login: async (input: LoginInput): Promise<LoginResult> => {
    const response = await send('/auth/login', { accept: 'application/json', method: 'POST', body: input, anonymous: true });
    const payload: unknown = await response.json().catch(() => undefined);
    const record = typeof payload === 'object' && payload !== null ? (payload as Record<string, unknown>) : {};
    if (!isAccessToken(record.access_token)) throw new ApiError('管理后台返回的登录结果无法识别。', response.status);
    const expires_at = record.expires_at;
    return {
      access_token: record.access_token,
      ...(typeof expires_at === 'number' && Number.isFinite(expires_at) ? { expires_at } : {}),
    };
  },
  /**
   * POST /api/auth/logout for the given token, the one the visitor had when asking to sign out.
   * Resolves when the server confirmed the revocation (204). A 401 means that session was already
   * invalid: send() has then dropped it, and only it. Any other failure rejects and leaves the session
   * untouched, so the caller never reports a revocation that did not happen.
   */
  logout: (token: string) => send('/auth/logout', { accept: 'application/json', method: 'POST', body: {}, token }),
  dashboard: (options?: RequestOptions) => request<DashboardData>('/dashboard', options),
  /** Bridge worker state: the same `running` the account save answers refer to in `restartRequired`. */
  status: (options?: RequestOptions) => request<BridgeStatus>('/status', options),
  /** Starts the bridge worker (bridge/admin_lifecycle.py); a failure (for example no review model configured) is the backend's `error` text. */
  startBridge: (options?: RequestOptions) => mutate<BridgeStatus>('/bridge/start', 'POST', {}, options),
  /**
   * Stops and starts the bridge worker so saved connection settings apply; the management service stays up.
   * The backend checks the saved configuration first, and refuses (409) while tasks, result notices or
   * attachments are still being handled.
   */
  restartBridge: (options?: RequestOptions) => mutate<BridgeStatus>('/bridge/restart', 'POST', {}, options),
  bots: (query: PageQuery, options?: RequestOptions) => request<Page<BotRow>>('/bots', { ...options, query }),
  reviews: (query: PageQuery & ReviewFilter, options?: RequestOptions) =>
    request<Page<ReviewRow>>('/reviews', { ...options, query }),
  sessions: (query: PageQuery & SessionFilter, options?: RequestOptions) =>
    request<Page<SessionRow>>('/sessions', { ...options, query }),
  inbound: (query: PageQuery & InboundFilter, options?: RequestOptions) =>
    request<Page<InboundRow>>('/inbound', { ...options, query }),
  imUsers: (query: PageQuery & ImUserFilter, options?: RequestOptions) =>
    request<Page<ImUserRow>>('/im-users', { ...options, query }),
  attachments: (query: PageQuery & AttachmentFilter, options?: RequestOptions) =>
    request<Page<AttachmentRow>>('/attachments', { ...options, query }),
  attachmentText: (id: number | string, options?: RequestOptions) =>
    requestText(`/attachments/${segment(id)}/preview`, options),
  attachmentBlob: (id: number | string, options?: RequestOptions) =>
    requestBlob(`/attachments/${segment(id)}/preview`, options),
  downloadAttachment,
  bot: (id: string, options?: RequestOptions) => request<BotDetail>(`/bots/${segment(id)}`, options),
  review: (id: number | string, options?: RequestOptions) => request<ReviewDetail>(`/reviews/${segment(id)}`, options),
  session: (id: string, query: PageQuery, options?: RequestOptions) =>
    request<SessionDetail>(`/sessions/${segment(id)}`, { ...options, query }),
  taskQueue: (query: PageQuery & TaskQueueFilter, options?: RequestOptions) =>
    request<Page<TaskQueueRow>>('/task-queue', { ...options, query }),
  taskQueueEntry: (id: string, options?: RequestOptions) =>
    request<TaskQueueDetail>(`/task-queue/${segment(id)}`, options),
  scheduledTasks: (query: PageQuery, options?: RequestOptions) =>
    request<Page<ScheduledTaskRow>>('/scheduled-tasks', { ...options, query }),
  scheduledTask: (id: number, options?: RequestOptions) =>
    request<ScheduledTaskDetail>(`/scheduled-tasks/${segment(id)}`, options),
  recordFilters: (options?: RequestOptions) => request<RecordFilters>('/record-filters', options),
  systemSettings: (options?: RequestOptions) => request<SystemSettings>('/system-settings', options),
  // 配置管理（bridge/admin_config.py）：camelCase，列表返回数组或 `{ items, total }`，密钥只写不读。
  models: (query: PageQuery, options?: RequestOptions) => request<ListResponse<ModelConfig>>('/models', { ...options, query }),
  model: (code: string, options?: RequestOptions) => request<ModelConfig>(`/models/${segment(code)}`, options),
  createModel: (input: ModelCreateInput, options?: RequestOptions) => mutate<ModelConfig>('/models', 'POST', input, options),
  updateModel: (code: string, input: ModelUpdateInput, options?: RequestOptions) =>
    mutate<ModelConfig>(`/models/${segment(code)}`, 'PUT', input, options),
  deleteModel: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/models/${segment(code)}`, 'DELETE', undefined, options),
  prompts: (query: PageQuery, options?: RequestOptions) => request<ListResponse<PromptConfig>>('/prompts', { ...options, query }),
  prompt: (code: string, options?: RequestOptions) => request<PromptConfig>(`/prompts/${segment(code)}`, options),
  createPrompt: (input: PromptInput, options?: RequestOptions) => mutate<PromptConfig>('/prompts', 'POST', input, options),
  updatePrompt: (code: string, input: Omit<PromptInput, 'code' | 'scene'>, options?: RequestOptions) =>
    mutate<PromptConfig>(`/prompts/${segment(code)}`, 'PUT', input, options),
  deletePrompt: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/prompts/${segment(code)}`, 'DELETE', undefined, options),
  restorePrompt: (code: string, options?: RequestOptions) =>
    mutate<PromptConfig>(`/prompts/${segment(code)}/restore`, 'POST', undefined, options),
  /** 意图审核器：保存后即时生效，之后的审核使用新的模型、提示词和超时。 */
  intentReviewers: (query: PageQuery, options?: RequestOptions) =>
    request<ListResponse<IntentReviewerConfig>>('/intent-reviewers', { ...options, query }),
  createIntentReviewer: (input: IntentReviewerInput, options?: RequestOptions) =>
    mutate<IntentReviewerConfig>('/intent-reviewers', 'POST', input, options),
  updateIntentReviewer: (code: string, input: IntentReviewerUpdateInput, options?: RequestOptions) =>
    mutate<IntentReviewerConfig>(`/intent-reviewers/${segment(code)}`, 'PUT', input, options),
  deleteIntentReviewer: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/intent-reviewers/${segment(code)}`, 'DELETE', undefined, options),
  resources: (query: PageQuery, options?: RequestOptions) =>
    request<ResourceList | ResourceConfig[]>('/resources', { ...options, query }),
  resource: (code: string, options?: RequestOptions) => request<ResourceConfig>(`/resources/${segment(code)}`, options),
  createResource: (input: ResourceInput, options?: RequestOptions) => mutate<ResourceConfig>('/resources', 'POST', input, options),
  updateResource: (code: string, input: ResourceInput, options?: RequestOptions) =>
    mutate<ResourceConfig>(`/resources/${segment(code)}`, 'PUT', input, options),
  deleteResource: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/resources/${segment(code)}`, 'DELETE', undefined, options),
  roles: (query: PageQuery, options?: RequestOptions) => request<ListResponse<RoleConfig>>('/roles', { ...options, query }),
  role: (code: string, options?: RequestOptions) => request<RoleConfig>(`/roles/${segment(code)}`, options),
  createRole: (input: RoleInput, options?: RequestOptions) => mutate<RoleConfig>('/roles', 'POST', input, options),
  updateRole: (code: string, input: Omit<RoleInput, 'code'>, options?: RequestOptions) =>
    mutate<RoleConfig>(`/roles/${segment(code)}`, 'PUT', input, options),
  deleteRole: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/roles/${segment(code)}`, 'DELETE', undefined, options),
  accounts: (query: PageQuery, options?: RequestOptions) => request<ListResponse<AccountConfig>>('/accounts', { ...options, query }),
  account: (code: string, options?: RequestOptions) => request<AccountConfig>(`/accounts/${segment(code)}`, options),
  createAccount: (input: AccountCreateInput, options?: RequestOptions) => mutate<AccountSaved>('/accounts', 'POST', input, options),
  /** Partial update: only the fields to change; `code` and `channel` are immutable and must not be sent. */
  updateAccount: (code: string, input: AccountUpdateInput, options?: RequestOptions) =>
    mutate<AccountSaved>(`/accounts/${segment(code)}`, 'PUT', input, options),
  deleteAccount: (code: string, options?: RequestOptions) =>
    mutate<{ code: string; deleted: boolean }>(`/accounts/${segment(code)}`, 'DELETE', undefined, options),
  /** Role override of one session: `roleCode` null means it inherits the account's default role. */
  sessionRole: (sessionId: string, options?: RequestOptions) =>
    request<SessionRole>(`/sessions/${segment(sessionId)}/role`, options),
  setSessionRole: (sessionId: string, roleCode: string | null, options?: RequestOptions) =>
    mutate<SessionRole>(`/sessions/${segment(sessionId)}/role`, 'PUT', { role_code: roleCode }, options),
  /** Reviewer override of one session: `reviewerCode` null means it inherits the Bot's default reviewer. */
  sessionReviewer: (sessionId: string, options?: RequestOptions) =>
    request<SessionReviewer>(`/sessions/${segment(sessionId)}/reviewer`, options),
  setSessionReviewer: (sessionId: string, reviewerCode: string | null, options?: RequestOptions) =>
    mutate<SessionReviewer>(`/sessions/${segment(sessionId)}/reviewer`, 'PUT', { reviewerCode }, options),
  /** Assigns a role to a chat that may not have appeared yet; the backend answers with the session it maps to. */
  setChatRole: (input: ChatRoleInput, options?: RequestOptions) =>
    mutate<ChatRoleResult>('/session-roles', 'POST', input, options),
  /** Markdown of one configuration guide; never contains the current access token. */
  configGuide: (audience: ConfigGuideAudience, options?: RequestOptions) => requestGuide(audience, options),
};
