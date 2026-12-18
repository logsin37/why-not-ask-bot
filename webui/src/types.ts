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

/** The detail also carries model config fields, paths and legacy grants, so unknown keys stay reachable. */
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

export type ReviewDetail = ReviewRow & Record<string, unknown>;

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

export interface SessionRow {
  session_id: string;
  channel: string;
  account_id: string;
  chat_type: string;
  chat_id: string;
  task_count: number;
  /** Unix seconds. */
  last_activity: number;
}

export interface Delivery {
  kind: string;
  status: string;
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
