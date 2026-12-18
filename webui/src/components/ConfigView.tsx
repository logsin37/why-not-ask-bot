import { Alert, Descriptions, Flex, Space, Table, Tag, Typography } from 'antd';
import type { Columns } from '../types';
import type { CSSProperties, ReactNode } from 'react';
import { formatNumber, isLongText, isPlainObject, isScalar } from '../format';
import { channelLabel, fieldLabel } from '../labels';
import { JsonBlock, JsonValue, isSecretKey } from './JsonView';
import { RbacView } from './RbacView';
import { ConfiguredTag, EnabledTag } from './Tags';

const { Text } = Typography;

export type FieldRenderer = (value: unknown, fieldKey: string) => ReactNode;

const DESCRIPTION_COLUMNS = { xs: 1, sm: 1, md: 2 };
export const DESCRIPTION_STYLES = {
  label: { whiteSpace: 'nowrap', width: 120 } as CSSProperties,
  content: { overflowWrap: 'anywhere' } as CSSProperties,
};

const ACCOUNT_SUMMARY_KEYS = ['id', 'channel', 'bot_id', 'enabled', 'has_secret'];

/** A single scalar: booleans as tags, numbers grouped, paths copyable, credentials never shown. */
export function ScalarValue({ value, fieldKey, emptyText = '未配置' }: { value: unknown; fieldKey: string; emptyText?: string }) {
  if (value === null || value === undefined || value === '') return <Text type="secondary">{emptyText}</Text>;
  if (typeof value === 'boolean') {
    if (/^has_/i.test(fieldKey)) return <ConfiguredTag ok={value} />;
    return value ? <Tag color="success">是</Tag> : <Tag>否</Tag>;
  }
  if (typeof value === 'number') return <Text>{formatNumber(value)}</Text>;
  if (typeof value === 'string') {
    if (isSecretKey(fieldKey)) return <Tag color="warning">已隐藏</Tag>;
    return (
      <Text style={{ wordBreak: 'break-all' }} copyable={value.length > 40 ? { text: value } : false}>
        {value}
      </Text>
    );
  }
  return <Text type="secondary">—</Text>;
}

export const TEXT_BLOCK_STYLE: CSSProperties = {
  margin: 0,
  padding: '8px 12px',
  background: '#fafafa',
  border: '1px solid #f0f0f0',
  borderRadius: 6,
  fontFamily: 'inherit',
  fontSize: 13,
  lineHeight: 1.6,
  whiteSpace: 'pre-wrap',
  overflowWrap: 'anywhere',
  maxHeight: 400,
  overflow: 'auto',
};

/** Plain text (request, result, prompt). React escapes it; nothing here is interpreted as HTML or Markdown. */
export function TextBlock({ value, empty = '暂无内容' }: { value: string | null | undefined; empty?: string }) {
  if (!value) return <Text type="secondary">{empty}</Text>;
  return (
    <pre className="text-block" style={TEXT_BLOCK_STYLE} tabIndex={0}>
      {value}
    </pre>
  );
}

function scalarToText(item: unknown): string {
  if (item === null || item === undefined || item === '') return '—';
  if (typeof item === 'boolean') return item ? '是' : '否';
  return String(item);
}

function pushErrors(target: string[], item: unknown): void {
  if (typeof item === 'string' && item) {
    target.push(item);
    return;
  }
  if (Array.isArray(item)) {
    for (const text of item) {
      if (typeof text === 'string' && text) target.push(text);
    }
    return;
  }
  if (isPlainObject(item)) {
    for (const [name, text] of Object.entries(item)) {
      if (typeof text === 'string' && text) target.push(`${fieldLabel(name)}：${text}`);
    }
  }
}

interface SplitEntries {
  notices: string[];
  scalars: Array<[string, unknown]>;
  blocks: Array<[string, unknown]>;
}

/** Separates per-section error notices from displayable scalar and composite entries. */
function splitEntries(value: Record<string, unknown>, renderers?: Record<string, FieldRenderer>): SplitEntries {
  const result: SplitEntries = { notices: [], scalars: [], blocks: [] };
  for (const [key, item] of Object.entries(value)) {
    if (key === 'error') {
      pushErrors(result.notices, item);
      continue;
    }
    if (key === 'errors') {
      pushErrors(result.notices, item);
      continue;
    }
    (isScalar(item) && (!isLongText(item) || renderers?.[key]) ? result.scalars : result.blocks).push([key, item]);
  }
  return result;
}

/** Top-level `error` / `errors` fields of a payload as display notices. */
export function collectNotices(value: unknown): string[] {
  return isPlainObject(value) ? splitEntries(value).notices : [];
}

/** An object that only carries `{ error: string }`: the backend could not load this section. */
export function sectionError(value: unknown): string | null {
  if (!isPlainObject(value) || typeof value.error !== 'string' || !value.error) return null;
  return Object.keys(value).every((key) => key === 'error') ? value.error : null;
}

function isShallow(value: Record<string, unknown>): boolean {
  return Object.keys(value).length <= 16 && Object.values(value).every(isScalar);
}

function AccountsView({ rows }: { rows: Record<string, unknown>[] }) {
  const columns: Columns<Record<string, unknown>> = [
    { title: 'ID', dataIndex: 'id', render: (value: unknown) => <Text strong>{scalarToText(value)}</Text> },
    {
      title: '渠道',
      dataIndex: 'channel',
      render: (value: unknown) => channelLabel(typeof value === 'string' ? value : null),
    },
    { title: 'BotID', dataIndex: 'bot_id', ellipsis: true, render: (value: unknown) => scalarToText(value) },
    { title: '启用', dataIndex: 'enabled', render: (value: unknown) => (typeof value === 'boolean' ? <EnabledTag enabled={value} /> : '—') },
    {
      title: 'Bot Secret',
      dataIndex: 'has_secret',
      render: (value: unknown) => (typeof value === 'boolean' ? <ConfiguredTag ok={value} /> : '—'),
    },
  ];
  return (
    <Table
      size="small"
      rowKey={(row, index) => String(row.id ?? index)}
      pagination={false}
      columns={columns}
      dataSource={rows}
      scroll={{ x: 'max-content' }}
      expandable={{
        expandedRowRender: (row) => {
          const rest = Object.fromEntries(Object.entries(row).filter(([key]) => !ACCOUNT_SUMMARY_KEYS.includes(key)));
          return Object.keys(rest).length > 0 ? <ConfigObject value={rest} /> : <Text type="secondary">无其他配置字段</Text>;
        },
      }}
    />
  );
}

/** Renders one composite value: typed when the shape is known, expandable JSON otherwise. */
export function renderComposite(fieldKey: string, value: unknown): ReactNode {
  if (isScalar(value)) return <ScalarValue value={value} fieldKey={fieldKey} />;
  if (isLongText(value)) return <TextBlock value={value} />;
  if (Array.isArray(value)) {
    if (value.length === 0) return <Text type="secondary">（空）</Text>;
    if (value.every(isScalar)) {
      return (
        <Space wrap size={[4, 4]}>
          {isSecretKey(fieldKey)
            ? <Tag color="warning">已隐藏</Tag>
            : value.map((item, index) => <Tag key={index}>{scalarToText(item)}</Tag>)}
        </Space>
      );
    }
    if (fieldKey === 'accounts' && value.every(isPlainObject)) return <AccountsView rows={value} />;
    return <JsonValue value={value} label={fieldLabel(fieldKey)} />;
  }
  if (isPlainObject(value)) {
    const error = sectionError(value);
    if (error) return <Alert type="error" showIcon message={error} />;
    if (fieldKey === 'access') return <RbacView value={value} />;
    if (isShallow(value)) return <ConfigObject value={value} />;
    return <JsonValue value={value} label={fieldLabel(fieldKey)} />;
  }
  return <JsonBlock value={value} />;
}

export interface ConfigObjectProps {
  value: Record<string, unknown>;
  /** Per-field overrides for scalars that have a friendlier typed representation. */
  renderers?: Record<string, FieldRenderer>;
  emptyText?: string;
}

/** Scalars as a bordered Descriptions, composites as titled blocks underneath, errors as alerts. */
export function ConfigObject({ value, renderers, emptyText = '未配置' }: ConfigObjectProps) {
  const { notices, scalars, blocks } = splitEntries(value, renderers);
  if (notices.length === 0 && scalars.length === 0 && blocks.length === 0) return <Text type="secondary">（空）</Text>;
  return (
    <Flex vertical gap="middle">
      {notices.map((notice, index) => (
        <Alert key={index} type="error" showIcon message={notice} />
      ))}
      {scalars.length > 0 && (
        <Descriptions
          bordered
          size="small"
          column={DESCRIPTION_COLUMNS}
          styles={DESCRIPTION_STYLES}
          items={scalars.map(([key, item]) => ({
            key,
            label: fieldLabel(key),
            children: renderers?.[key] ? renderers[key](item, key) : <ScalarValue value={item} fieldKey={key} emptyText={emptyText} />,
          }))}
        />
      )}
      {blocks.map(([key, item]) => (
        <ConfigSection key={key} fieldKey={key} value={item} />
      ))}
    </Flex>
  );
}

/** A named block for one config field whose value is nested or long. */
export function ConfigSection({ fieldKey, value, heading = true }: { fieldKey: string; value: unknown; heading?: boolean }) {
  return (
    <div>
      {heading && <Text strong>{fieldLabel(fieldKey)}</Text>}
      <div style={{ marginTop: heading ? 8 : 0 }}>{renderComposite(fieldKey, value)}</div>
    </div>
  );
}
