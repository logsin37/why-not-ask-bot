/** API contract of the bridge admin backend: read-only records plus the configuration management endpoints. */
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
  /** Reviewer the call was made with, as stored with the record. Null for records written before reviewers were configurable. */
  reviewer_code: string | null;
  reviewer_name: string | null;
  outcome: Outcome;
  elapsed_ms: number | null;
  inbox_seq: number | null;
  reason_code: string | null;
}

/** Single record; the model is a technical detail that only this endpoint gives, never a list. */
export interface ReviewDetail extends ReviewRow {
  model: string;
  http_status: number | null;
  finish_reason: string | null;
  usage: Record<string, number> | null;
  request_options: Record<string, unknown> | null;
  request_payload: { model: string; response_format: { type: string }; messages: Array<{ role: string; content: string }> } | null;
  response: { verdict?: string; reason_code?: string; reason?: string } | null;
  provider_response: Record<string, unknown> | null;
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

/** GET /api/status：桥接 worker 的运行态。`running` 与保存账号时的 `restartRequired` 同源。 */
export interface BridgeStatus {
  running: boolean;
  /** 一次启停正在进行；不是任务数。 */
  busy: boolean;
  /** 最近一次启动或运行失败的原因，没有则为空串。 */
  error?: string | null;
  /** 各 Bot 的企微长连接是否已认证。 */
  connected?: Record<string, boolean>;
}

/** Options for the record (review / session) filters, taken from stored records rather than current config. */
export interface RecordFilters {
  accounts: Array<{ id: string; channel: string }>;
  /** Reviewers that stored review records name: the snapshot code and name of each. */
  reviewers: Array<{ code: string; name: string | null }>;
}

export interface ReviewFilter {
  channel?: string;
  account_id?: string;
  outcome?: string;
  reviewer_code?: string;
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

/** 定时任务执行记录（scheduled_tasks）：定时任务每跑一次记一行。 */
export type ScheduledTaskStatus = 'running' | 'completed' | 'error';

export interface ScheduledTaskRow {
  /** Row id; the detail API is keyed by it. */
  id: number;
  /** ID of this execution record (`st-…`); unrelated to the Bot task IDs (`t-…`) shown elsewhere. */
  task_id: string;
  /** Job kind, e.g. `attachment_cleanup`; the console picks the detail component by it. */
  task_type: string;
  /** Unix seconds. */
  started_at: number;
  /** Unix seconds; null while running. For a run cut off by a restart it is the time of the next bridge start. */
  finished_at: number | null;
  status: ScheduledTaskStatus;
}

/** Detail of one execution. `detail` is null while the run is still going or when nothing was recorded. */
export type ScheduledTaskDetail = ScheduledTaskRow & { detail: Record<string, unknown> | null };

/** An expired attachment the cleanup left registered for the next run. */
export interface DeferredAttachment {
  /** Attachment ID (`a-…`). */
  id: string;
  /** `unchecked` (original artifact could not be verified) or `delete_failed`. */
  reason: string;
  /** Short summary: a fixed sentence or an exception class name, never a path. */
  error: string;
}

/**
 * `detail` of an `attachment_cleanup` run. The bridge writes every count, but a record cut off before the
 * first count or written by another version may miss some, so the view reads them defensively.
 */
export interface AttachmentCleanupDetail {
  /** Expired registrations scanned this run: cleaned + unchecked + delete_failed. Absent until the scan query
   *  has succeeded, so a run that failed before scanning or was cut off by a restart does not read as 0. */
  scanned?: number | null;
  /** Registrations removed. The original artifact may already have been gone, or was replaced and kept. */
  cleaned?: number;
  /** Of the cleaned ones: the original path now holds a different file, which was kept. */
  replaced?: number;
  /** Registration kept because the original artifact could not be verified (symlinked path, unreadable). */
  unchecked?: number;
  /** Registration kept because deleting the original artifact or the staged copy failed (e.g. permission). */
  delete_failed?: number;
  /** First deferred attachments with an error summary; may be shorter than unchecked + delete_failed. */
  deferred?: DeferredAttachment[];
  /** Why the run ended in `error`: an exception class name, or the restart-recovery notice. */
  error?: string;
  /** True when the bridge marked this run `error` at its next start because the process went away mid-run. */
  interrupted?: boolean;
}

/**
 * 配置管理契约（/api/models、/api/prompts、/api/intent-reviewers、/api/resources、/api/roles、
 * /api/accounts、/api/sessions/{id}/role、/api/sessions/{id}/reviewer），对应后端 bridge/admin_config.py。
 *
 * 字段为 camelCase。读取时密钥只有 `hasApiKey` / `hasSecret`；写入时 `apiKey`、`secret` 只收不发，
 * 省略表示保持不变。PUT 省略的字段保持不变，可为 null 的字段传 null 表示清空；多出的字段会被拒绝，
 * 所以写请求只带这里列出的字段。个别读取字段同时接受早期约定的别名（见各字段注释）。
 */

/** 列表接口返回数组或 `{ items, total, … }`；`itemsOf` 两种都读。 */
export type ListResponse<T> = T[] | { items: T[]; total?: number; page?: number; page_size?: number };

export interface ModelConfig {
  code: string;
  name: string;
  baseUrl: string;
  modelId: string;
  /** 是否已保存 API Key（早期约定写作 `hasKey`）；Key 本身不会返回。 */
  hasApiKey?: boolean;
  hasKey?: boolean;
  /** Unix seconds. */
  createdAt?: number;
  updatedAt?: number;
}

/** 新建模型：API Key 必填。 */
export interface ModelCreateInput {
  code: string;
  name: string;
  baseUrl: string;
  modelId: string;
  apiKey: string;
}

/** 更新模型：省略的字段保持不变；带上 `apiKey` 表示替换（null 表示清除）。 */
export interface ModelUpdateInput {
  name?: string;
  baseUrl?: string;
  modelId?: string;
  apiKey?: string;
}

/** What a prompt is used for. Fixed when the prompt is created. */
export type PromptScene = 'intent_review' | 'reply_style';

export interface PromptConfig {
  code: string;
  /** 所属场景：`intent_review` 给意图审核器使用，`reply_style` 是 Bot 的回复风格（早期约定写作 `scenarioCode`）。 */
  scene?: string;
  scenarioCode?: string;
  name: string;
  content: string;
  /** 内置的默认提示词：不能删除，可以修改和恢复。 */
  isDefault: boolean;
  /** Unix seconds. */
  createdAt?: number;
  updatedAt?: number;
}

/** 写入提示词：新建时选择 `scene`，创建后不能修改，所以更新时不带。 */
export interface PromptInput {
  code?: string;
  scene?: PromptScene;
  name: string;
  content: string;
}

/** GET /api/intent-reviewers 的一项：入站请求派发前做安全审核所用的模型、提示词和超时。 */
export interface IntentReviewerConfig {
  code: string;
  name: string;
  /** /api/models 的 code。 */
  modelCode: string;
  /** 场景为 `intent_review` 的提示词。 */
  promptCode: string;
  /** 秒，0 < timeout ≤ 120。 */
  timeout: number;
  /** false：所选模型还没有填写 API Key（或尚未选择），审核不会放行。 */
  ready?: boolean;
  sessions: number;
  /** Unix seconds. */
  createdAt?: number;
  updatedAt?: number;
}

/** 新建意图审核器。 */
export interface IntentReviewerInput {
  code: string;
  name: string;
  modelCode: string;
  promptCode: string;
  timeout: number;
}

/** 更新意图审核器：code 创建后不可修改，写请求不带。 */
export type IntentReviewerUpdateInput = Omit<IntentReviewerInput, 'code'>;

/** 可以手工登记的资源类型；本机 Skill 由后台动态列出，只读。 */
export type ResourceKind = 'path' | 'tool' | 'mcp';
export type PathMode = 'read' | 'write';
export type PathConcurrency = 'parallel' | 'exclusive';

export interface ResourceConfig {
  code: string;
  /** path / tool / mcp / skill。 */
  kind: string;
  description: string;
  /** path: 绝对路径（可用 `~` 或 `@system-temp`）。 */
  path?: string | null;
  /** path: read / write 至少一项。 */
  modes?: PathMode[] | null;
  /** path: 可写路径的调度方式，缺省为 exclusive。 */
  concurrency?: PathConcurrency | null;
  /** tool / mcp: OpenCode 权限动作名。 */
  action?: string | null;
  /** tool: 匹配规则。 */
  pattern?: string | null;
  /** tool: 工作目录，仅 shell 使用。 */
  workdir?: string | null;
  /** skill: Skill 名。 */
  skill?: string | null;
  /** true：`~/.agents/skills` 下的本机 Skill，自动出现、只读。 */
  dynamic?: boolean;
  /** 来源：`stored` 或 `skill`。 */
  source?: string | null;
  /** 引用它的角色。 */
  usedByRoles?: string[];
}

/** GET /api/resources 的对象形态：列表之外还带着后台已知的原生动作。 */
export interface ResourceList {
  items?: ResourceConfig[];
  total?: number;
  nativeActions?: string[];
}

/** 写入资源：只带所选类型的字段；类型创建后不能修改。 */
export interface ResourceInput {
  code?: string;
  kind: ResourceKind;
  description: string;
  path?: string;
  modes?: PathMode[];
  concurrency?: PathConcurrency;
  action?: string;
  pattern?: string;
  workdir?: string | null;
}

export interface RoleConfig {
  code: string;
  name: string;
  description?: string | null;
  /** 引用的资源 code（早期约定写作 `resourceCodes`），可以包含本机 Skill。 */
  resources?: string[];
  resourceCodes?: string[];
  /** 把它列为可用角色的账号。 */
  accounts?: string[];
  /** 把它设为默认角色的账号。 */
  isDefaultFor?: string[];
  /** 单独指定了它的会话数。 */
  sessions?: number;
  /** Unix seconds. */
  createdAt?: number;
  updatedAt?: number;
}

export interface RoleInput {
  code?: string;
  name: string;
  description?: string;
  resources: string[];
}

/** 按 Bot 调用 wecom-cli 做人员登记的入口；`configDir` 是 CLI 的授权目录。 */
export interface WecomIdentity {
  /** 命令名（如 `wecom-cli`）或可执行文件的绝对路径。 */
  cli: string;
  configDir: string;
}

export interface AccountConfig {
  code: string;
  name: string;
  channel: string;
  botId: string;
  enabled: boolean;
  /** 是否已保存 Bot Secret；Secret 本身不会返回。 */
  hasSecret: boolean;
  externalTenant?: string | null;
  mentionPrefix?: string | null;
  /** 默认意图审核器（/api/intent-reviewers 的 code）：没有单独指定审核器的会话使用它；null 表示不设。 */
  defaultReviewerCode?: string | null;
  /** 回复风格提示词（scene 为 `reply_style` 的提示词 code）；null 表示不附加回复风格。 */
  replyStylePromptCode?: string | null;
  /** 默认角色，必须是可用角色之一（早期约定写作 `defaultRoleCode`）；null 表示不设。 */
  defaultRole?: string | null;
  defaultRoleCode?: string | null;
  /** 可用角色（早期约定写作 `roleCodes`）。 */
  roles?: string[];
  roleCodes?: string[];
  /** 任务代管人：可以代发起人查询、续接任务的发消息人 ID。 */
  taskDelegates?: string[];
  /** 发言人显示名：发消息人 ID → 名称。 */
  userNames?: Record<string, string>;
  /** 群聊显示名：群 ID → 名称。 */
  groupNames?: Record<string, string>;
  /** null 或缺省：不启用企微身份登记。 */
  wecomIdentity?: WecomIdentity | null;
  /** 已有任务或会话历史的账号不能删除，只能停用。 */
  hasHistory?: boolean;
  /** Unix seconds. */
  createdAt?: number;
  updatedAt?: number;
}

/** 新建账号；`secret` 只收不发。停用的账号可以不填 `secret`。 */
export interface AccountCreateInput {
  code: string;
  name: string;
  channel: string;
  botId: string;
  enabled: boolean;
  secret?: string;
  externalTenant?: string | null;
  mentionPrefix?: string | null;
  defaultReviewerCode?: string | null;
  replyStylePromptCode?: string | null;
  defaultRole?: string | null;
  roles: string[];
  taskDelegates?: string[];
  userNames?: Record<string, string>;
  groupNames?: Record<string, string>;
  wecomIdentity?: WecomIdentity | null;
}

/**
 * 更新账号：code、channel 与 botId 创建后不可修改，写请求不带（后台拒绝更换 BotID，换机器人请新建账号）；
 * 省略的字段保持不变。
 */
export interface AccountUpdateInput {
  name?: string;
  enabled?: boolean;
  secret?: string;
  externalTenant?: string | null;
  mentionPrefix?: string | null;
  defaultReviewerCode?: string | null;
  replyStylePromptCode?: string | null;
  defaultRole?: string | null;
  roles?: string[];
  taskDelegates?: string[];
  userNames?: Record<string, string>;
  groupNames?: Record<string, string>;
  wecomIdentity?: WecomIdentity | null;
}

/**
 * 保存账号的响应。`connectionChanged`：这次保存新增或修改了桥接启动时才读取的连接信息，要等桥接（重新）启动才生效；
 * 角色授权、默认审核器和回复风格即时生效，为 false。`restartRequired`：桥接正在运行，所以要重启才生效；为 false 而连接信息有改动时，
 * 说明桥接没有运行，下次启动即生效。旧版后台只有 `restartRequired`。
 */
export type AccountSaved = AccountConfig & { connectionChanged?: boolean; restartRequired?: boolean };

/** GET / PUT /api/sessions/{id}/role 的结果。 */
export interface SessionRole {
  sessionId: string;
  accountId: string;
  chatType: string;
  chatId: string;
  /** 单独指定的角色；null 表示没有覆盖、继承账号默认角色。 */
  roleCode: string | null;
  inherited: boolean;
  /** 实际生效的角色：覆盖或账号默认；角色已不存在或不再分配给该账号时为 null。 */
  effectiveRoleCode: string | null;
}

/** GET / PUT /api/sessions/{id}/reviewer 的结果。 */
export interface SessionReviewer {
  /** 单独指定的审核器；null 表示没有覆盖、继承 Bot 的默认审核器。 */
  reviewerCode: string | null;
  inherited: boolean;
  /** 实际生效的审核器：覆盖或 Bot 默认；两者都没有，或审核器已不存在时为 null。 */
  effectiveReviewerCode: string | null;
}

/** 给会话指定角色，会话可以还没出现过：按账号、会话类型和企微 ID（私聊是用户 ID，群聊是群 ID）定位。 */
export interface ChatRoleInput {
  accountId: string;
  chatType: 'single' | 'group';
  chatId: string;
  /** 账号的可用角色之一。 */
  roleCode: string;
}

/** POST /api/session-roles 的结果：这条指定对应的会话信息；会话还没产生时可能没有 `sessionId`。 */
export type ChatRoleResult = Omit<SessionRole, 'sessionId'> & { sessionId?: string | null };

export type ConfigGuideAudience = 'human' | 'ai';
