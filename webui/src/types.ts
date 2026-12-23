/** Read-only API contract of the bridge admin backend. */
import type { TableProps } from 'antd';

/** antd table column list for a row type (the root `antd` entry does not export ColumnsType). */
export type Columns<T> = NonNullable<TableProps<T>['columns']>;

export type Connection = 'disabled' | 'stopped' | 'connected' | 'disconnected';

export type Outcome = 'allow' | 'block' | 'error' | 'started';

export interface Page<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export interface BotRow {
  id: string;
  channel: string;
  bot_id: string;
  enabled: boolean;
  connection: Connection;
  has_secret: boolean;
}

/** The detail also carries model config fields, paths and the RBAC `access` policy, so unknown keys stay reachable. */
export type BotDetail = BotRow & Record<string, unknown>;

export interface ReviewRow {
  id: number;
  /** Unix seconds. */
  started: number;
  channel: string | null;
  account_id: string | null;
  model: string;
  outcome: Outcome;
  elapsed_ms: number | null;
  inbox_seq: number | null;
  reason_code: string | null;
}

export interface ReviewDetail extends ReviewRow {
  http_status: number | null;
  finish_reason: string | null;
  usage: Record<string, number> | null;
  request_options: Record<string, unknown> | null;
  request_payload: { model: string; response_format: { type: string }; messages: Array<{ role: string; content: string }> } | null;
  response: { verdict?: string; reason_code?: string; reason?: string } | null;
  provider_response: Record<string, unknown> | null;
}

export interface ReviewerRow {
  id: string;
  name?: string;
  model: string;
  base_url?: string | null;
  has_key: boolean;
  /** Latest review call made with the same model; historical endpoints are not recorded. */
  last_call?: ReviewRow | null;
}

export type ReviewerDetail = ReviewerRow & Record<string, unknown>;

export interface ReplyStylePreview {
  path: string;
  markdown: string;
}

export interface ReviewerPromptPreview {
  source: 'custom' | 'builtin';
  markdown: string;
}

export interface SessionRow {
  session_id: string;
  channel: string | null;
  account_id: string;
  chat_type: string;
  chat_id: string;
  chat_name: string | null;
  task_count: number;
  /** Unix seconds. */
  last_activity: number | null;
}

/** `/任务`, `/结果` and `/取消` are `task_command`; `/继续` starts a new delegation and stays `conversation`. */
export type InboundType = 'conversation' | 'binding' | 'task_command' | 'unknown';
export type InboundStatus = 'completed' | 'running' | 'cancelling' | 'cancelled' | 'rejected' | 'error';
export type InboundStepStatus = 'wait' | 'success' | 'running' | 'cancelling' | 'cancelled' | 'rejected' | 'error';

export interface InboundStep {
  key: string;
  status: InboundStepStatus;
  detail: string | null;
  review_id?: number;
  reason_code?: string | null;
  http_status?: number | null;
  finish_reason?: string | null;
}

export interface InboundRow {
  seq: number;
  received: number;
  message_id: string;
  channel: string;
  account_id: string;
  chat_type: string;
  chat_id: string;
  message_type: string | null;
  task_id: string | null;
  type: InboundType;
  status: InboundStatus;
  steps: InboundStep[];
}

export interface InboundFilter extends SessionFilter {
  type?: string;
  status?: string;
}

export interface Delivery {
  kind: string;
  status: string;
}

/** One verified IM sender as recorded per bridge account. Text fields are plain strings, never HTML. */
export interface ImUserRow {
  channel: string | null;
  /** Bridge account ID. */
  account_id: string;
  /** Sender ID from the channel callback. */
  sender_id: string;
  name: string | null;
  alias: string | null;
  departments: string[];
  position: string | null;
  /** Unix seconds; the first time this sender was verified. */
  verified_at: number | null;
  /** Unix seconds. */
  refreshed_at: number | null;
}

export interface SessionTask {
  id: string;
  /** Unix seconds. */
  received: number;
  state: string;
  model?: string | null;
  request_text?: string | null;
  result?: string | null;
  detail?: string | null;
  deliveries?: Delivery[] | null;
}

export interface SessionDetail extends SessionRow {
  workspace_path: string | null;
  workspace_path_source: 'recorded' | 'configured' | null;
  tasks: Page<SessionTask>;
}

export interface TrendPoint {
  date: string;
  allow: number;
  block: number;
  error: number;
}

export interface DashboardData {
  running: boolean;
  busy: boolean;
  error?: string | null;
  bots: { enabled: number; online: number; total: number };
  today: { allow: number; block: number; error: number };
  trend: TrendPoint[];
  recent_errors: ReviewRow[];
}

export interface SystemSettings {
  configured?: boolean;
  error?: string;
  errors?: Record<string, string>;
  paths?: Record<string, unknown>;
  config?: unknown;
  [key: string]: unknown;
}

/** Options for the record (review / session) filters, taken from stored records rather than current config. */
export interface RecordFilters {
  accounts: Array<{ id: string; channel: string }>;
  models: string[];
}

export interface ReviewFilter {
  channel?: string;
  account_id?: string;
  outcome?: string;
  model?: string;
}

export interface SessionFilter {
  channel?: string;
  account_id?: string;
  chat_type?: string;
}

export interface ImUserFilter {
  channel?: string;
  account_id?: string;
  /** Substring of the name or alias. */
  q?: string;
}

/** Bot → 附件的投递状态；后端已把原始状态收敛为这三种。 */
export type AttachmentStatus = 'pending' | 'sent' | 'error';

/** How the admin console can show an attachment. HTML, SVG and code are plain source text. */
export type PreviewKind = 'image' | 'video' | 'audio' | 'markdown' | 'text' | 'unsupported';

export interface AttachmentRow {
  id: string | number;
  task_id: string | null;
  /** Original file name; used as the download name. */
  name: string;
  /** Session-relative logical path as registered by the bridge; shown only, never opened. */
  path: string;
  /** MIME type detected by the bridge at registration. */
  mime: string;
  /** Size in bytes as registered. */
  size: number;
  /** Unix seconds. */
  registered_at: number | null;
  status: AttachmentStatus;
  /** Actual failure reason; only meaningful for `error`. */
  detail: string | null;
  /** Bridge chat key of the session. */
  chat_key: string | null;
  session_id: string | null;
  channel: string | null;
  account_id: string;
  chat_type: string;
  chat_name: string | null;
  chat_id: string;
  preview_kind: PreviewKind;
}

export interface AttachmentFilter {
  channel?: string;
  account_id?: string;
  status?: string;
  chat_type?: string;
}

/** Tasks the bridge has accepted but not finished; the queue list only ever holds these two states. */
export type QueueState = 'queued' | 'running';

/** `session` = same-session ordering, `path` = overlapping write path. */
export type QueueBlockerKind = 'session' | 'path';

/** One task that keeps a queued task from being dispatched. */
export interface QueueBlocker {
  kind: QueueBlockerKind;
  task_id: string;
  /** State of the blocking task: queued (earlier in the same session), running, cancelling or uncertain. */
  state: string;
  /** Write path of the queued task that overlaps; null for session blockers. */
  path: string | null;
  /** Write path of the blocking task; null for session blockers. */
  blocking_path: string | null;
}

export type QueueReason =
  | 'bridge_stopped'
  | 'bot_disabled'
  | 'session_blocked'
  | 'path_blocked'
  | 'slots_full'
  | 'waiting_schedule'
  | 'unknown';

export interface QueueRuntime {
  bridge_running: boolean;
  /** null when the running config cannot be read or does not contain this Bot. */
  bot_enabled: boolean | null;
  /** Workers the running Bridge is executing right now; null when no Bridge is running. */
  slots_used: number | null;
  slots_total: number | null;
}

/** Why a queued task has not been dispatched, computed at request time. */
export interface QueueDiagnosis {
  /** First (most decisive) entry of `reasons`. */
  reason: QueueReason;
  /** Every reason that currently applies, most decisive first. */
  reasons: QueueReason[];
  /** Empty when nothing blocks the task. */
  blockers: QueueBlocker[];
  runtime: QueueRuntime;
}

export interface TaskQueueRow {
  id: string;
  /** Unix seconds, the inbox `received` time used by the other record pages. */
  received: number | null;
  state: QueueState;
  /** 会话标识, the same `session_id` the session list shows. */
  session_id: string;
  channel: string | null;
  account_id: string;
  chat_type: string;
  chat_id: string;
  chat_name: string | null;
}

/** Detail of a task that is still queued; any other state (or an unknown id) is a 404. */
export type TaskQueueDetail = TaskQueueRow & { queue: QueueDiagnosis };

export interface TaskQueueFilter extends SessionFilter {
  state?: string;
}
