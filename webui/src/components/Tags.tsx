import { Tag, Tooltip, Typography } from 'antd';
import { own } from '../format';
import {
  CONNECTION_TAGS,
  DELIVERY_KIND_LABELS,
  DELIVERY_STATUS_TAGS,
  OUTCOME_TAGS,
  QUEUE_STATE_TAGS,
  SCHEDULED_TASK_STATUS_TAGS,
  TASK_STATE_TAGS,
  channelLabel,
  chatTypeLabel,
  titledCode,
  type TagSpec,
} from '../labels';
import type { Connection, Outcome } from '../types';

const { Text } = Typography;

function SpecTag({ spec, fallback }: { spec: TagSpec | undefined; fallback: string }) {
  const value: TagSpec = spec ?? { text: fallback, color: 'default' };
  const tag = <Tag color={value.color}>{value.text}</Tag>;
  return value.hint ? <Tooltip title={value.hint}>{tag}</Tooltip> : tag;
}

export function OutcomeTag({ outcome }: { outcome: string }) {
  return <SpecTag spec={OUTCOME_TAGS[outcome as Outcome]} fallback={outcome} />;
}

export function ConnectionTag({ connection }: { connection: string }) {
  return <SpecTag spec={CONNECTION_TAGS[connection as Connection]} fallback={connection} />;
}

export function TaskStateTag({ state }: { state: string }) {
  return <SpecTag spec={TASK_STATE_TAGS[state]} fallback={state} />;
}

/** Bot → 任务队列 的状态：queued 读作「队列中」；其余状态沿用任务状态标签。 */
export function QueueStateTag({ state }: { state: string }) {
  return <SpecTag spec={QUEUE_STATE_TAGS[state] ?? TASK_STATE_TAGS[state]} fallback={state} />;
}

export function ScheduledTaskStatusTag({ status }: { status: string }) {
  return <SpecTag spec={own(SCHEDULED_TASK_STATUS_TAGS, status)} fallback={status} />;
}

export function DeliveryTag({ kind, status }: { kind: string; status: string }) {
  const spec = DELIVERY_STATUS_TAGS[status];
  const name = DELIVERY_KIND_LABELS[kind] ?? kind;
  const tag = (
    <Tag color={spec?.color ?? 'default'}>
      {name}：{spec?.text ?? status}
    </Tag>
  );
  return spec?.hint ? <Tooltip title={spec.hint}>{tag}</Tooltip> : tag;
}

export function EnabledTag({ enabled }: { enabled: boolean }) {
  return enabled ? <Tag color="success">已启用</Tag> : <Tag>未启用</Tag>;
}

export function ConfiguredTag({ ok }: { ok: boolean }) {
  return ok ? <Tag color="success">已配置</Tag> : <Tag color="warning">未配置</Tag>;
}

export function ChatTypeTag({ chatType }: { chatType: string }) {
  return <Tag color={chatType === 'group' ? 'blue' : undefined}>{chatTypeLabel(chatType)}</Tag>;
}

/**
 * The reviewer a review record was made with: the name and code stored with the record. Records from
 * before reviewers were configurable carry none; they read as not recorded and are never matched
 * against the reviewers configured now.
 */
export function ReviewerCell({ code, name }: { code: string | null | undefined; name?: string | null }) {
  return code ? <Text>{titledCode(code, name)}</Text> : <Text type="secondary">未记录</Text>;
}
