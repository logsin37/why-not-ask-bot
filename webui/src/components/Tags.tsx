import { Tag, Tooltip } from 'antd';
import {
  CONNECTION_TAGS,
  DELIVERY_KIND_LABELS,
  DELIVERY_STATUS_TAGS,
  OUTCOME_TAGS,
  TASK_STATE_TAGS,
  channelLabel,
  chatTypeLabel,
  type TagSpec,
} from '../labels';
import type { Connection, Outcome } from '../types';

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
