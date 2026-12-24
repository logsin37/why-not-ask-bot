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
import type { AuthState } from './auth';

export interface RequestOptions {
  signal?: AbortSignal;
}

export interface PageQuery {
  page: number;
  page_size: number;
}

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'DELETE';

/** Query parameters are any plain object of string / number / boolean / null / undefined values. */

export class ApiError extends Error {
  readonly status: number | null;

  constructor(message: string, status: number | null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

let auth: AuthState = { mode: 'basic' };

export function configureAuth(next: AuthState): void {
  auth = next;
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
  if (status === 401) {
    return auth.mode === 'basic'
      ? '登录认证失败，请重新打开管理页并输入用户名和密码。'
      : '管理链接已失效，请重新运行 start.py 打开本机管理页。';
  }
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
 *  Bearer token (token mode) travels in the header and error bodies still arrive as ApiError. */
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

function authHeaders(accept: string): Record<string, string> {
  const headers: Record<string, string> = { Accept: accept };
  if (auth.mode === 'token') {
    if (!auth.token) throw new ApiError('缺少管理令牌，请重新运行 start.py 打开本机管理页。', 401);
    headers.Authorization = `Bearer ${auth.token}`;
  }
  return headers;
}

interface SendOptions extends RequestOptions {
  query?: object;
  accept: string;
  method?: HttpMethod;
  /** JSON request body; when omitted no body and no content type are sent. */
  body?: unknown;
}

async function send(path: string, { signal, query, accept, method = 'GET', body }: SendOptions): Promise<Response> {
  let response: Response;
  try {
    const headers = authHeaders(accept);
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    response = await fetch(buildUrl(path, query), {
      method,
      headers,
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      credentials: 'same-origin',
      cache: 'no-store',
      signal,
    });
  } catch (error) {
    if (signal?.aborted || isAbortError(error)) throw new DOMException('Aborted', 'AbortError');
    // Raised here before anything was sent (a missing bearer token): that is not a connection failure.
    if (error instanceof ApiError) throw error;
    throw new ApiError('无法连接到管理后台，请确认管理服务仍在运行。', null);
  }
  if (response.ok) return response;
  const payload: unknown = await response.json().catch(() => undefined);
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  throw new ApiError(describe(response.status, payload), response.status);
}

function segment(id: number | string): string {
  return encodeURIComponent(String(id));
}

const GUIDE_FIELDS = ['markdown', 'content', 'text', 'body'];

/** Free text shown in the console never contains the current admin token, whatever the backend sent. */
function redactToken(text: string): string {
  const token = auth.mode === 'token' ? auth.token : undefined;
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
  /** Markdown of one configuration guide; never contains the admin token. */
  configGuide: (audience: ConfigGuideAudience, options?: RequestOptions) => requestGuide(audience, options),
};
