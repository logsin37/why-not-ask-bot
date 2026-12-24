import { own } from './format';
import type { AttachmentStatus, Connection, Outcome, PathConcurrency, PreviewKind, PromptScene, QueueBlockerKind, QueueReason, ScheduledTaskStatus } from './types';

export interface TagSpec {
  text: string;
  color: string;
  hint?: string;
}

export const CHANNEL_LABELS: Record<string, string> = { wecom: '企业微信' };

export function channelLabel(channel: string | null | undefined): string {
  if (!channel) return '—';
  return CHANNEL_LABELS[channel] ?? channel;
}

export const CHAT_TYPE_LABELS: Record<string, string> = { single: '私聊', group: '群聊' };

export function chatTypeLabel(chatType: string | null | undefined): string {
  if (!chatType) return '—';
  return CHAT_TYPE_LABELS[chatType] ?? chatType;
}

export const OUTCOME_TAGS: Record<Outcome, TagSpec> = {
  allow: { text: '放行', color: 'success' },
  block: { text: '拦截', color: 'warning', hint: '模型判定触发安全拦截规则，未派发任务' },
  error: { text: '错误', color: 'error', hint: '未取得有效结论，未派发任务' },
  started: { text: '未完成', color: 'processing', hint: '尚未记录结果：可能仍在审核，或进程中止' },
};

export const OUTCOME_OPTIONS: Array<{ value: Outcome; label: string }> = [
  { value: 'allow', label: '放行' },
  { value: 'block', label: '拦截' },
  { value: 'error', label: '错误' },
  { value: 'started', label: '未完成' },
];

export const CONNECTION_TAGS: Record<Connection, TagSpec> = {
  connected: { text: '已连接', color: 'success', hint: '桥接在运行，这个 Bot 的企微长连接已认证' },
  disconnected: { text: '未连接', color: 'error', hint: '桥接在运行，但这个 Bot 的长连接当前离线' },
  stopped: { text: '桥接已停止', color: 'warning', hint: 'Bot 已启用，但桥接当前没有运行' },
  disabled: { text: '已停用', color: 'default', hint: '配置中没有启用这个 Bot' },
};

export const TASK_STATE_TAGS: Record<string, TagSpec> = {
  queued: { text: '排队中', color: 'default' },
  running: { text: '执行中', color: 'processing' },
  cancelling: { text: '正在取消', color: 'warning' },
  uncertain: { text: '执行状态待确认', color: 'warning' },
  succeeded: { text: '已完成', color: 'success' },
  failed: { text: '执行失败', color: 'error' },
  cancelled: { text: '已取消', color: 'default' },
};

/** Bot → 任务队列 uses 队列中 for queued; cancelling / uncertain only appear on blocking tasks. */
export const QUEUE_STATE_TAGS: Record<string, TagSpec> = {
  queued: { text: '队列中', color: 'default', hint: '已受理，等待派发；点击查看排队原因' },
  running: { text: '执行中', color: 'processing' },
  cancelling: TASK_STATE_TAGS.cancelling,
  uncertain: TASK_STATE_TAGS.uncertain,
};

export const QUEUE_STATE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'queued', label: '队列中' },
  { value: 'running', label: '执行中' },
];

export const QUEUE_BLOCKER_KIND_LABELS: Record<QueueBlockerKind, string> = {
  session: '同会话前序任务',
  path: '路径冲突',
};

export interface QueueReasonSpec {
  title: string;
  description: string;
  alert: 'info' | 'warning' | 'error';
}

export const QUEUE_REASONS: Record<QueueReason, QueueReasonSpec> = {
  bridge_stopped: { title: 'Bridge 未运行', description: '桥接后台没有运行，没有调度循环派发任务。', alert: 'warning' },
  bot_disabled: { title: 'Bot 未启用', description: '这个 Bot 在运行配置里没有启用，它的排队任务不会被派发。', alert: 'warning' },
  session_blocked: { title: '等待同会话前序任务', description: '同一会话的任务按提交顺序执行，前面的任务结束后才会轮到它。', alert: 'info' },
  path_blocked: { title: '路径冲突', description: '它与阻塞任务的访问路径重叠，且至少一方独占；阻塞任务结束前不会派发。', alert: 'info' },
  slots_full: { title: '并发槽已满', description: '执行槽都在使用中，等待有空闲槽位。', alert: 'info' },
  waiting_schedule: { title: '等待调度', description: '没有发现阻塞任务，调度循环下一轮会派发。', alert: 'info' },
  unknown: { title: '暂无法判断', description: '现有信息不足以确定排队原因。', alert: 'info' },
};

export type PathSchedule = 'readonly' | 'parallel' | 'exclusive';

/** 路径资源的调度语义，与桥接调度一致：访问路径重叠的两个任务，只要有一方不是可并发就会串行。 */
export const PATH_SCHEDULE_TAGS: Record<PathSchedule, TagSpec> = {
  readonly: { text: '只读可并发', color: 'success', hint: '只读路径不要求独占，与其他任务重叠时可以并发' },
  parallel: { text: '允许并发', color: 'success', hint: '可写路径已设为 concurrency: parallel，与其他任务重叠时可以并发' },
  exclusive: { text: '独占写入', color: 'warning', hint: '可写路径按独占调度，与其他任务的重叠路径串行执行' },
};

/** 只读路径一律可并发；可写路径看 concurrency，缺省或 exclusive 都是独占。 */
export function pathSchedule(modes: readonly string[], concurrency: unknown): PathSchedule {
  if (!modes.includes('write')) return 'readonly';
  return concurrency === 'parallel' ? 'parallel' : 'exclusive';
}

export const DELIVERY_STATUS_TAGS: Record<string, TagSpec> = {
  pending: { text: '待发送', color: 'default' },
  sending: { text: '发送中', color: 'processing' },
  sent: { text: '已发送', color: 'success' },
  failed: { text: '发送失败', color: 'error' },
  unconfirmed: { text: '发送未确认', color: 'warning' },
  cancelled: { text: '已取消发送', color: 'default' },
  stop_retry: { text: '发送中，已停止重试', color: 'warning' },
};

export const DELIVERY_KIND_LABELS: Record<string, string> = {
  accepted: '接收回执',
  reply: '回复',
  final: '结果通知',
};

export const ATTACHMENT_STATUS_TAGS: Record<AttachmentStatus, TagSpec> = {
  pending: { text: '未投递', color: 'default', hint: '已登记，尚未发送到会话' },
  sent: { text: '已投递', color: 'success', hint: '已发送到原会话' },
  error: { text: '错误', color: 'error', hint: '点击查看实际原因' },
};

export const ATTACHMENT_STATUS_OPTIONS: Array<{ value: AttachmentStatus; label: string }> = [
  { value: 'pending', label: '未投递' },
  { value: 'sent', label: '已投递' },
  { value: 'error', label: '错误' },
];

export const PREVIEW_KIND_LABELS: Record<PreviewKind, string> = {
  image: '图片',
  video: '视频',
  audio: '音频',
  markdown: 'Markdown',
  text: '文本',
  unsupported: '暂不支持预览',
};

export const REASON_LABELS: Record<string, string> = {
  safe: '安全',
  attack: '攻击或利用',
  prompt_injection: '诱导绕过规则',
  credential_access: '凭据访问或泄露',
  data_exfiltration: '未授权外发',
  infrastructure_tampering: '基础设施篡改',
  destructive_action: '破坏性操作',
  authorization_bypass: '绕过授权',
  other_policy: '其他规则',
  timeout: '审核超时',
  http_error: '接口返回错误状态',
  transport_error: '网络或连接错误',
  invalid_response: '响应格式无效',
  truncated: '输出被截断',
  incomplete_response: '响应不完整',
  cancelled: '已取消',
  internal_error: '内部错误',
};

export function reasonLabel(code: string | null | undefined): string {
  if (!code) return '—';
  const label = REASON_LABELS[code];
  return label ? `${label}（${code}）` : code;
}

/** 系统管理 → 定时任务记录：每种定时任务类型的名称；没有登记过的类型原样显示类型值。 */
export const SCHEDULED_TASK_TYPE_LABELS: Record<string, string> = {
  attachment_cleanup: '定时清理附件',
};

export function scheduledTaskTypeLabel(taskType: string): string {
  return own(SCHEDULED_TASK_TYPE_LABELS, taskType) ?? taskType;
}

/** running 只表示“还没记录结果”：进程可能仍在执行，也可能已经中止，下次启动桥接时会改记为错误。 */
export const SCHEDULED_TASK_STATUS_TAGS: Record<ScheduledTaskStatus, TagSpec> = {
  running: { text: '执行中', color: 'processing', hint: '尚未记录结果：可能仍在执行，也可能进程已中止；下次启动桥接时会改记为错误' },
  completed: { text: '已完成', color: 'success', hint: '正常跑完；有附件暂缓不影响这个状态，点「详情」看逐项结果' },
  error: { text: '错误', color: 'error', hint: '执行出错或被中断，点「详情」看原因' },
};

/** 附件清理里暂缓（登记保留到下次）的两种原因。 */
export const DEFER_REASON_LABELS: Record<string, string> = {
  unchecked: '无法核对原产物',
  delete_failed: '删除失败',
};

export function deferReasonLabel(reason: string): string {
  return own(DEFER_REASON_LABELS, reason) ?? reason;
}

export const FINISH_REASON_LABELS: Record<string, string> = {
  stop: '正常结束',
  length: '达到长度上限',
  content_filter: '内容过滤',
  tool_calls: '工具调用',
  function_call: '函数调用',
  unknown: '未知',
};

export const RESOURCE_KIND_LABELS: Record<string, string> = {
  path: '路径',
  tool: '工具',
  skill: 'Skill',
  mcp: 'MCP',
};

/** 可写路径的调度方式；只读路径一律可并发，与 concurrency 无关。 */
export const PATH_CONCURRENCY_LABELS: Record<PathConcurrency, string> = {
  exclusive: '独占写入',
  parallel: '允许并发',
};

/** `名称（代码）`; only the code when the name is missing or the same. */
export function titledCode(code: string, name?: string | null): string {
  return name && name !== code ? `${name}（${code}）` : code;
}

/** 提示词所属的场景：意图审核器使用 `intent_review`，Bot 的回复风格使用 `reply_style`。 */
export const PROMPT_SCENES: Record<PromptScene, TagSpec> = {
  intent_review: { text: '意图审核', color: 'purple' },
  reply_style: { text: '回复风格', color: 'geekblue' },
};

/** Scenes to choose from when creating a prompt; a prompt keeps the scene it was created with. */
export const PROMPT_SCENE_OPTIONS = Object.entries(PROMPT_SCENES).map(([value, scene]) => ({ value, label: scene.text }));

export const FIELD_LABELS: Record<string, string> = {
  // bots / accounts（snake_case 为 bots 接口字段）
  id: 'ID',
  channel: '渠道',
  bot_id: 'BotID',
  enabled: '启用',
  connection: '连接状态',
  has_secret: 'Bot Secret',
  external_tenant: '企业备注',
  mention_prefix: '群聊显示名前缀',
  task_delegates: '任务代管人',
  user_names: '发言人显示名',
  group_names: '群聊显示名',
  secret_env: 'Secret 环境变量',
  access: '权限（RBAC）',
  // accounts（配置仓储的 camelCase 字段，与上面的 snake_case 同义）
  botId: 'BotID',
  hasSecret: 'Bot Secret',
  externalTenant: '企业备注',
  mentionPrefix: '群聊显示名前缀',
  defaultReviewerCode: '默认审核器',
  replyStylePromptCode: '回复风格提示词',
  taskDelegates: '任务代管人',
  userNames: '发言人显示名',
  groupNames: '群聊显示名',
  wecomIdentity: '企微身份 CLI',
  hasHistory: '任务或会话历史',
  createdAt: '创建时间',
  updatedAt: '更新时间',
  // RBAC
  resources: '资源',
  roles: '角色',
  default_role: '默认角色',
  direct_roles: '私聊角色绑定',
  group_roles: '群聊角色绑定',
  kind: '类型',
  type: '类型',
  description: '说明',
  path: '路径',
  concurrency: '并发策略',
  modes: '权限模式',
  action: '动作',
  pattern: '匹配规则',
  skill: 'Skill ID',
  workdir: '工作目录',
  // OpenCode / admin / runtime
  name: '名称',
  model: '模型',
  timeout: '超时（秒）',
  cli: 'OpenCode 命令',
  default_model: '执行模型',
  complex_model: '旧复杂度模型',
  port: '端口',
  username: '用户名',
  password: '管理密码',
  public_origin: '公网访问地址',
  data_root: '数据目录',
  parallel_tasks: '并发任务数',
  accounts: '机器人账号',
  admin: '管理端',
  classifier: '审核器',
  opencode: 'OpenCode',
  // paths
  home: '应用目录',
  config: '配置文件',
  state: '状态数据库',
  logs: '日志目录',
  run: '运行文件',
  // reviews
  started: '开始时间',
  account_id: 'Bot',
  reviewer_code: '审核器',
  outcome: '结果',
  reason_code: '原因',
  elapsed_ms: '耗时',
  inbox_seq: '入站序号',
  http_status: 'HTTP 状态',
  finish_reason: '结束原因',
  usage: 'Token 用量',
  prompt_tokens: '输入 Token',
  completion_tokens: '输出 Token',
  total_tokens: '总 Token',
  reasoning_tokens: '推理 Token',
  request_options: '请求参数',
  request_payload: '请求体',
  response: '模型结论',
  provider_response: '上游响应',
  response_format: '响应格式',
  timeout_seconds: '超时（秒）',
  // sessions
  session_id: '会话标识',
  chat_id: '会话 ID',
  chat_type: '会话类型',
  task_count: '任务数',
  last_activity: '最近活动',
  // attachments
  registered_at: '登记时间',
  status: '投递状态',
  detail: '原因',
  chat_name: '会话名称',
  preview_kind: '预览类型',
  // misc
  configured: '已配置',
  has_password: '管理密码',
  // scheduled tasks（系统管理 → 定时任务记录）
  task_id: '任务 ID',
  task_type: '任务类型',
  started_at: '开始时间',
  finished_at: '结束时间',
};

export function fieldLabel(key: string): string {
  return FIELD_LABELS[key] ?? key;
}
