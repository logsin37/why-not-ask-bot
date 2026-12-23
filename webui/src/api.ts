import type {
  AttachmentFilter,
  AttachmentRow,
  BotDetail,
  BotRow,
  DashboardData,
  ImUserFilter,
  ImUserRow,
  InboundFilter,
  InboundRow,
  Page,
  RecordFilters,
  ReplyStylePreview,
  ReviewDetail,
  ReviewFilter,
  ReviewRow,
  ReviewerDetail,
  ReviewerPromptPreview,
  ReviewerRow,
  ScheduledTaskDetail,
  ScheduledTaskRow,
  SessionDetail,
  SessionFilter,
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

function authHeaders(accept: string): Record<string, string> {
  const headers: Record<string, string> = { Accept: accept };
  if (auth.mode === 'token') {
    if (!auth.token) throw new ApiError('缺少管理令牌，请重新运行 start.py 打开本机管理页。', 401);
    headers.Authorization = `Bearer ${auth.token}`;
  }
  return headers;
}

async function send(
  path: string,
  { signal, query, accept }: RequestOptions & { query?: object; accept: string },
): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(buildUrl(path, query), {
      method: 'GET',
      headers: authHeaders(accept),
      credentials: 'same-origin',
      cache: 'no-store',
      signal,
    });
  } catch (error) {
    if (signal?.aborted || isAbortError(error)) throw new DOMException('Aborted', 'AbortError');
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
  bots: (query: PageQuery, options?: RequestOptions) => request<Page<BotRow>>('/bots', { ...options, query }),
  reviewers: (query: PageQuery, options?: RequestOptions) => request<Page<ReviewerRow>>('/reviewers', { ...options, query }),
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
  replyStyle: (id: string, options?: RequestOptions) => request<ReplyStylePreview>(`/bots/${segment(id)}/reply-style`, options),
  reviewer: (id: string, options?: RequestOptions) => request<ReviewerDetail>(`/reviewers/${segment(id)}`, options),
  reviewerPrompt: (id: string, options?: RequestOptions) => request<ReviewerPromptPreview>(`/reviewers/${segment(id)}/prompt`, options),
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
};
