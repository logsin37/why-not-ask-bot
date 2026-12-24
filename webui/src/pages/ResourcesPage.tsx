import { PlusOutlined } from '@ant-design/icons';
import { App, Button, Checkbox, Empty, Form, Input, Radio, Select, Space, Table, Tag, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { EditorModal, EditorProps, RULES, SuggestSelect, type Suggestion } from '../components/ConfigEditor';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { resourceRule } from '../components/RbacView';
import { isDynamicResource, nativeActionsOf, roleResourceCodes, useConfigItems, useConfigList } from '../configData';
import { useDrawerSelection, useMutation } from '../hooks';
import { PATH_CONCURRENCY_LABELS, RESOURCE_KIND_LABELS } from '../labels';
import { tablePagination } from '../pagination';
import type { PathConcurrency, PathMode, ResourceConfig, ResourceInput, ResourceKind } from '../types';

const { Text } = Typography;

/** Kinds that can be registered here; Skills are discovered by the backend and listed read-only. */
const KINDS: ResourceKind[] = ['path', 'tool', 'mcp'];

const KIND_OPTIONS = KINDS.map((kind) => ({ value: kind, label: `${RESOURCE_KIND_LABELS[kind] ?? kind}（${kind}）` }));

const MODE_OPTIONS: Array<{ value: PathMode; label: string }> = [
  { value: 'read', label: '读取' },
  { value: 'write', label: '写入' },
];

const CONCURRENCY_OPTIONS = (Object.keys(PATH_CONCURRENCY_LABELS) as PathConcurrency[]).map((value) => ({
  value,
  label: PATH_CONCURRENCY_LABELS[value],
}));

/** Fields that belong to one kind only; they start over whenever another kind is picked. */
const KIND_FIELDS: Pick<ResourceFormValues, 'path' | 'modes' | 'concurrency' | 'action' | 'pattern' | 'workdir'> = {
  path: undefined,
  modes: ['read'],
  concurrency: 'exclusive',
  action: undefined,
  pattern: undefined,
  workdir: undefined,
};

interface ResourceFormValues {
  code: string;
  kind: ResourceKind;
  description: string;
  path?: string;
  modes?: PathMode[];
  concurrency?: PathConcurrency;
  action?: string;
  pattern?: string;
  workdir?: string;
}

function readModes(modes: PathMode[] | null | undefined): PathMode[] {
  const values = (modes ?? []).filter((mode): mode is PathMode => mode === 'read' || mode === 'write');
  return values.length > 0 ? Array.from(new Set(values)) : ['read'];
}

/** Form values of a resource; malformed lists fall back to the defaults. */
function formValuesOf(resource: ResourceConfig | null): ResourceFormValues {
  if (!resource) return { ...KIND_FIELDS, code: '', kind: 'path', description: '' };
  return {
    code: resource.code,
    kind: resource.kind as ResourceKind,
    description: resource.description,
    path: resource.path ?? undefined,
    modes: readModes(resource.modes),
    concurrency: resource.concurrency === 'parallel' ? 'parallel' : 'exclusive',
    action: resource.action ?? undefined,
    pattern: resource.pattern ?? undefined,
    workdir: resource.workdir ?? undefined,
  };
}

/** Fields of the chosen kind only; an empty workdir is sent as null so an update can clear it. */
function toInput(values: ResourceFormValues, withCode: boolean): ResourceInput {
  const input: ResourceInput = { kind: values.kind, description: values.description.trim() };
  if (withCode) input.code = values.code.trim();
  switch (values.kind) {
    case 'path':
      input.path = values.path?.trim();
      input.modes = values.modes;
      // Only a writable path is scheduled by this setting.
      input.concurrency = values.modes?.includes('write') ? values.concurrency : undefined;
      break;
    case 'tool':
      input.action = values.action?.trim();
      input.pattern = values.pattern?.trim();
      input.workdir = values.workdir?.trim() || null;
      break;
    case 'mcp':
      input.action = values.action?.trim();
      break;
  }
  return input;
}

function ResourceEditor({
  open,
  editing,
  nativeActions,
  onClose,
  onSaved,
}: EditorProps<ResourceConfig> & { nativeActions: string[] }) {
  const { message } = App.useApp();
  const [form] = Form.useForm<ResourceFormValues>();
  const kind = Form.useWatch('kind', form) ?? editing?.kind ?? 'path';
  const modes = Form.useWatch('modes', form) ?? editing?.modes ?? ['read'];
  const readOnly = !readModes(modes).includes('write');
  const save = useMutation(async (values: ResourceFormValues) => {
    if (editing) await api.updateResource(editing.code, toInput(values, false));
    else await api.createResource(toInput(values, true));
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: ResourceFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    const code = editing?.code ?? values.code.trim();
    message.success(editing ? `资源 ${code} 已更新，即时生效` : `资源 ${code} 已创建`);
    onClose();
    onSaved();
  };

  // The backend lists the native actions it knows; any other action name can still be typed.
  const actions: Suggestion[] = nativeActions.map((action) => ({ value: action, label: action }));
  const actionHint = nativeActions.length > 0 ? `后台已知的原生动作有 ${nativeActions.length} 项，也可以直接填写其他动作名。` : '后台没有提供原生动作列表，可直接手动填写。';

  const pathExtra = (
    <span>
      绝对路径，可用 <Text code>~</Text> 或 <Text code>@system-temp</Text>；须位于 data_root、<Text code>~/code/hand</Text> 或系统临时目录内，只读资源还可以在 <Text code>~/.agents</Text> 内。
    </span>
  );

  return (
    <EditorModal
      open={open}
      title={editing ? `编辑资源 · ${editing.code}` : '新建资源'}
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      note="资源的修改即时生效：引用它的角色马上按新规则授权。本机 Skill 自动出现在列表里，不用在这里登记。"
    >
      <Form
        form={form}
        layout="vertical"
        clearOnDestroy
        preserve={false}
        initialValues={formValuesOf(editing)}
        onValuesChange={(changed) => {
          // Another kind means other fields: start them over instead of keeping hidden values.
          if (changed.kind !== undefined) form.setFieldsValue(KIND_FIELDS);
        }}
        onFinish={submit}
      >
        <Form.Item
          name="code"
          label="代码"
          validateFirst
          rules={RULES.code}
          extra={editing ? undefined : '唯一标识，创建后不可修改；不能与本机 Skill 重名。'}
        >
          <Input disabled={Boolean(editing)} />
        </Form.Item>
        <Form.Item name="kind" label="类型" rules={[{ required: true, message: '请选择类型' }]} extra={editing ? '类型创建后不能修改。' : undefined}>
          <Select options={KIND_OPTIONS} disabled={Boolean(editing)} />
        </Form.Item>
        <Form.Item name="description" label="说明" validateFirst rules={RULES.description}>
          <Input maxLength={500} />
        </Form.Item>

        {kind === 'path' ? (
          <>
            <Form.Item name="path" label="路径" validateFirst rules={RULES.path} extra={pathExtra}>
              <Input placeholder="/home/me/project" />
            </Form.Item>
            <Form.Item name="modes" label="权限模式（modes）" rules={RULES.modes}>
              <Checkbox.Group options={MODE_OPTIONS} />
            </Form.Item>
            <Form.Item
              name="concurrency"
              label="并发策略（concurrency）"
              extra={
                readOnly
                  ? '只读路径一律可并发，这一项不参与调度。'
                  : '可写路径与其他任务的路径重叠时：独占写入=排队串行，允许并发=同时执行。'
              }
            >
              <Radio.Group options={CONCURRENCY_OPTIONS} disabled={readOnly} />
            </Form.Item>
          </>
        ) : null}

        {kind === 'tool' ? (
          <>
            <Form.Item name="action" label="工具动作（action）" validateFirst rules={RULES.action} extra={actionHint}>
              <SuggestSelect options={actions} placeholder="选择原生动作，或直接填写" />
            </Form.Item>
            <Form.Item
              name="pattern"
              label="匹配规则（pattern）"
              validateFirst
              rules={RULES.pattern}
              extra="动作参数的匹配规则，由 OpenCode 判定。文件动作和 skill 不能登记为工具，请使用路径资源。"
            >
              <Input maxLength={512} />
            </Form.Item>
            <Form.Item name="workdir" label="工作目录（workdir）" extra="仅 shell 工具使用；填绝对路径，留空表示不限制。">
              <Input />
            </Form.Item>
          </>
        ) : null}

        {kind === 'mcp' ? (
          <Form.Item
            name="action"
            label="MCP 工具动作（action）"
            validateFirst
            rules={RULES.mcpAction}
            extra="OpenCode 不返回 MCP 工具列表，动作只能手工登记，形如 服务器_工具。"
          >
            <Input placeholder="如 weather_lookup" />
          </Form.Item>
        ) : null}
      </Form>
    </EditorModal>
  );
}

export function ResourcesPage() {
  const { message } = App.useApp();
  const list = useConfigList<ResourceConfig>(api.resources);
  const nativeActions = useMemo(() => nativeActionsOf(list.data), [list.data]);
  // Fallback for the delete hint when a row does not say which roles use it.
  const roles = useConfigItems(api.roles);
  const usedBy = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const role of roles.items) {
      for (const code of roleResourceCodes(role)) map.set(code, [...(map.get(code) ?? []), role.name || role.code]);
    }
    return map;
  }, [roles.items]);
  const editor = useDrawerSelection<ResourceConfig | null>();
  const remove = useMutation(async (code: string) => {
    await api.deleteResource(code);
  });
  const [removing, setRemoving] = useState<string>();
  const [actionError, setActionError] = useState<Error>();
  const current = editor.current;

  const handleDelete = async (row: ResourceConfig): Promise<void> => {
    setRemoving(row.code);
    setActionError(undefined);
    const result = await remove.run(row.code);
    setRemoving(undefined);
    if (result.ok) {
      message.success(`已删除资源 ${row.code}`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  const columns: Columns<ResourceConfig> = [
    {
      title: '代码',
      dataIndex: 'code',
      render: (value: string, row: ResourceConfig) =>
        isDynamicResource(row) ? (
          <Space size={6}>
            <Text>{value}</Text>
            <Tag color="cyan">本机 Skill · 动态</Tag>
          </Space>
        ) : (
          <RecordLink onClick={() => editor.open(row)} title="编辑资源">
            {value}
          </RecordLink>
        ),
    },
    {
      title: '类型',
      dataIndex: 'kind',
      render: (value: string) => <Tag>{RESOURCE_KIND_LABELS[value] ? `${RESOURCE_KIND_LABELS[value]}（${value}）` : value || '—'}</Tag>,
    },
    { title: '说明', dataIndex: 'description', ellipsis: true, render: (value: string) => value || '—' },
    { title: '规则', key: 'rule', render: (_: unknown, row: ResourceConfig) => resourceRule(row.kind, { ...row }) },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: ResourceConfig) => {
        if (isDynamicResource(row)) {
          return (
            <Text type="secondary" style={{ fontSize: 12 }}>
              只读：由本机 Skill 目录自动生成
            </Text>
          );
        }
        // The row names the roles itself when the backend provides it; otherwise fall back to the role list.
        const used = row.usedByRoles ?? usedBy.get(row.code) ?? [];
        const reason = used.length > 0 ? `被角色 ${used.join('、')} 引用，先在角色里移除再删除` : null;
        return (
          <Space size={0}>
            <RowAction label="编辑" onClick={() => editor.open(row)} />
            <ConfirmRowAction
              label="删除"
              danger
              title="删除这个资源？"
              description={`${row.code} 删除后不可恢复。`}
              loading={removing === row.code}
              disabled={reason !== null}
              disabledReason={reason ?? undefined}
              onConfirm={() => void handleDelete(row)}
            />
          </Space>
        );
      },
    },
  ];

  return (
    <>
      <PageHeader
        title="资源"
        description="可以授予角色的路径、工具和 MCP 动作；本机 Skill 由后台动态列出。修改即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => editor.open(null)}>
              新建资源
            </Button>
            <RefreshButton loading={list.loading} onClick={list.reload} />
          </>
        }
      />
      {list.error && <LoadError error={list.error} onRetry={list.reload} />}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<ResourceConfig>
        rowKey="code"
        columns={columns}
        dataSource={list.items}
        loading={list.loading}
        pagination={tablePagination(list.total, list.page, list.pageSize)}
        onChange={(pagination) => list.onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={list.error ? '数据未加载，请先重试' : '还没有配置资源'} />,
        }}
      />
      {current !== undefined && (
        <ResourceEditor
          key={current?.code ?? 'new'}
          open={editor.isOpen}
          editing={current}
          nativeActions={nativeActions}
          onClose={editor.close}
          onSaved={list.reload}
        />
      )}
    </>
  );
}
