import { Alert, Descriptions, Empty, Flex, Space, Table, Tag, Typography } from 'antd';
import type { Columns } from '../types';
import type { ReactNode } from 'react';
import { isPlainObject } from '../format';
import { PATH_SCHEDULE_TAGS, RESOURCE_KIND_LABELS, pathSchedule } from '../labels';
import { DESCRIPTION_STYLES } from './ConfigView';
import { JsonBlock, JsonValue } from './JsonView';

const { Text } = Typography;

interface ResourceRow {
  id: string;
  kind: string;
  description: string;
  rule: ReactNode;
}

interface RoleRow {
  id: string;
  resources: string[];
  bindings: number;
}

interface BindingRow {
  key: string;
  scope: string;
  target: string;
  role: string | null;
}

function readStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

function readText(value: unknown): string {
  return typeof value === 'string' ? value : value === undefined || value === null ? '' : String(value);
}

function isAccessShape(value: Record<string, unknown>): boolean {
  return ['resources', 'roles', 'default_role', 'direct_roles', 'group_roles'].some((key) => key in value);
}

/** Typed one-line rule of a resource (path / tool / skill / mcp); shared with the resource management page. */
export function resourceRule(kind: string, raw: Record<string, unknown>): ReactNode {
  switch (kind) {
    case 'path': {
      const modes = readStrings(raw.modes);
      const schedule = PATH_SCHEDULE_TAGS[pathSchedule(modes, raw.concurrency)];
      return (
        <Space wrap size={[4, 4]}>
          <Text style={{ wordBreak: 'break-all' }}>{readText(raw.path) || '—'}</Text>
          {modes.map((mode) => (
            <Tag key={mode}>{mode === 'read' ? '读取' : mode === 'write' ? '写入' : mode}</Tag>
          ))}
          <Tag color={schedule.color} title={`调度：${schedule.hint}`}>{schedule.text}</Tag>
        </Space>
      );
    }
    case 'tool':
      return (
        <Space wrap size={[4, 4]}>
          <Tag>{readText(raw.action) || '—'}</Tag>
          <Text code>{readText(raw.pattern) || '—'}</Text>
          {raw.workdir ? <Text type="secondary">工作目录：{readText(raw.workdir)}</Text> : null}
        </Space>
      );
    case 'skill':
      return (
        <Space wrap size={[4, 4]}>
          <Tag>skill</Tag>
          <Text code>{readText(raw.skill) || '—'}</Text>
          <Text style={{ wordBreak: 'break-all' }}>{readText(raw.path) || '—'}</Text>
        </Space>
      );
    case 'mcp':
      return (
        <Space wrap size={[4, 4]}>
          <Tag>mcp</Tag>
          <Text code>{readText(raw.action) || '—'}</Text>
        </Space>
      );
    default:
      return <JsonBlock value={raw} />;
  }
}

const BINDING_COLUMNS: Columns<BindingRow> = [
  { title: '会话类型', dataIndex: 'scope', render: (scope: string) => <Tag color={scope === '群聊' ? 'blue' : undefined}>{scope}</Tag> },
  {
    title: '会话 ID',
    dataIndex: 'target',
    render: (value: string) => (
      <Text style={{ wordBreak: 'break-all' }} copyable={value.length > 24 ? { text: value } : false}>
        {value}
      </Text>
    ),
  },
  {
    title: '角色',
    dataIndex: 'role',
    render: (role: string | null) => (role ? <Tag color="blue">{role}</Tag> : <Tag color="red">停用（显式禁用）</Tag>),
  },
];

/** Typed, read-only view of an account's `access` (resources → roles → bindings). */
export function RbacView({ value }: { value: unknown }) {
  if (!isPlainObject(value) || !isAccessShape(value)) return <JsonValue value={value} label="权限" />;

  const resourceMap = isPlainObject(value.resources) ? value.resources : {};
  const roleMap = isPlainObject(value.roles) ? value.roles : {};
  const resources: Array<{ id: string; raw: Record<string, unknown> }> = Object.entries(resourceMap).map(([id, raw]) => ({
    id,
    raw: isPlainObject(raw) ? raw : {},
  }));
  const known = new Set(resources.map((item) => item.id));

  const bindings: BindingRow[] = [];
  const collect = (raw: unknown, scope: string) => {
    if (!isPlainObject(raw)) return;
    for (const [target, role] of Object.entries(raw)) {
      bindings.push({
        key: `${scope}:${target}`,
        scope,
        target,
        role: typeof role === 'string' && role ? role : null,
      });
    }
  };
  collect(value.direct_roles, '私聊');
  collect(value.group_roles, '群聊');

  const defaultRole = typeof value.default_role === 'string' && value.default_role ? value.default_role : null;
  const usage = new Map<string, number>();
  const addUsage = (role: string) => usage.set(role, (usage.get(role) ?? 0) + 1);
  if (defaultRole) addUsage(defaultRole);
  bindings.forEach((binding) => binding.role && addUsage(binding.role));

  const roles: RoleRow[] = Object.entries(roleMap).map(([id, raw]) => ({
    id,
    resources: isPlainObject(raw) ? readStrings(raw.resources) : [],
    bindings: usage.get(id) ?? 0,
  }));

  const resourceRows: ResourceRow[] = resources.map(({ id, raw }) => {
    const kind = readText(raw.kind);
    return {
      id,
      kind,
      description: readText(raw.description),
      rule: resourceRule(kind, raw),
    };
  });

  const extra = Object.fromEntries(
    Object.entries(value).filter(([key]) => !['resources', 'roles', 'default_role', 'direct_roles', 'group_roles'].includes(key)),
  );

  return (
    <Flex vertical gap="middle">
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={[
          {
            key: 'default_role',
            label: '默认角色',
            children: defaultRole ? (
              <Space wrap size={[4, 4]}>
                <Tag color="blue">{defaultRole}</Tag>
                {roles.some((role) => role.id === defaultRole) ? null : <Tag color="red">未定义</Tag>}
              </Space>
            ) : (
              <Text type="secondary">未设置：仅处理显式分配角色的会话</Text>
            ),
          },
          {
            key: 'scale',
            label: '规模',
            children: `${resources.length} 个资源 · ${roles.length} 个角色 · ${bindings.length} 条会话绑定`,
          },
        ]}
      />

      <Text strong>角色</Text>
      <Table<RoleRow>
        size="small"
        rowKey="id"
        pagination={false}
        dataSource={roles}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="未定义角色" /> }}
        columns={[
          { title: '角色', dataIndex: 'id', render: (id: string) => <Text strong>{id}</Text> },
          {
            title: '引用的资源',
            dataIndex: 'resources',
            render: (ids: string[]) =>
              ids.length === 0 ? (
                <Text type="secondary">无（仅对话和整理）</Text>
              ) : (
                <Space wrap size={[4, 4]}>
                  {ids.map((item) => (
                    <Tag key={item} color={known.has(item) ? 'blue' : 'red'}>
                      {item}
                      {known.has(item) ? '' : '（未定义）'}
                    </Tag>
                  ))}
                </Space>
              ),
          },
          {
            title: '绑定会话',
            dataIndex: 'bindings',
            align: 'end',
            render: (count: number) => (count > 0 ? `${count} 个` : '—'),
          },
        ]}
      />

      <Text strong>资源</Text>
      <Table<ResourceRow>
        size="small"
        rowKey="id"
        pagination={false}
        dataSource={resourceRows}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="未定义资源" /> }}
        columns={[
          { title: '资源', dataIndex: 'id', render: (id: string) => <Text strong>{id}</Text> },
          {
            title: '类型',
            dataIndex: 'kind',
            render: (kind: string) => <Tag>{RESOURCE_KIND_LABELS[kind] ?? kind ?? '—'}</Tag>,
          },
          { title: '说明', dataIndex: 'description', render: (text: string) => text || '—' },
          { title: '规则', dataIndex: 'rule', render: (_: unknown, row: ResourceRow) => row.rule },
          {
            title: '引用它的角色',
            key: 'used',
            render: (_: unknown, row: ResourceRow) => {
              const used = roles.filter((role) => role.resources.includes(row.id)).map((role) => role.id);
              return used.length === 0 ? (
                <Text type="secondary">未被引用</Text>
              ) : (
                <Space wrap size={[4, 4]}>
                  {used.map((item) => (
                    <Tag key={item}>{item}</Tag>
                  ))}
                </Space>
              );
            },
          },
        ]}
      />

      {bindings.length > 0 && (
        <>
          <Text strong>会话绑定</Text>
          <Table<BindingRow>
            size="small"
            rowKey="key"
            pagination={false}
            columns={BINDING_COLUMNS}
            dataSource={bindings}
            scroll={{ x: 'max-content' }}
          />
          <Text type="secondary">SQLite 中的单会话绑定优先于这里的 YAML 配置。</Text>
        </>
      )}

      {Object.keys(extra).length > 0 && <JsonValue value={extra} label="其他权限字段" />}
    </Flex>
  );
}
