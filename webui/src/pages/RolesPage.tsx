import { PlusOutlined } from '@ant-design/icons';
import { Alert, App, Button, Empty, Form, Input, Select, Space, Table, Tag, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { EditorModal, EditorProps, RULES } from '../components/ConfigEditor';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { accountDefaultRole, accountRoles, isDynamicResource, roleResourceCodes, useConfigItems, useConfigList } from '../configData';
import { useDrawerSelection, useMutation } from '../hooks';
import { RESOURCE_KIND_LABELS } from '../labels';
import { tablePagination } from '../pagination';
import type { ResourceConfig, RoleConfig, RoleInput } from '../types';

const { Text } = Typography;

interface RoleFormValues {
  code: string;
  name: string;
  description?: string;
  resources: string[];
}

function toInput(values: RoleFormValues, withCode: boolean): RoleInput {
  const input: RoleInput = { name: values.name.trim(), description: values.description?.trim() ?? '', resources: values.resources ?? [] };
  if (withCode) input.code = values.code.trim();
  return input;
}

function RoleEditor({ open, editing, resources, onClose, onSaved }: EditorProps<RoleConfig> & { resources: ResourceConfig[] }) {
  const { message } = App.useApp();
  const [form] = Form.useForm<RoleFormValues>();
  const save = useMutation(async (values: RoleFormValues) => {
    if (editing) await api.updateRole(editing.code, toInput(values, false));
    else await api.createRole(toInput(values, true));
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: RoleFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    const code = editing?.code ?? values.code.trim();
    message.success(editing ? `角色 ${code} 已更新，授权即时生效` : `角色 ${code} 已创建`);
    onClose();
    onSaved();
  };

  // Every resource of the list can be granted, including the dynamic Skills; a granted code that
  // is missing from the loaded list stays selectable, flagged.
  const options = useMemo(() => {
    const known = new Set(resources.map((resource) => resource.code));
    const listed = resources.map((resource) => ({
      value: resource.code,
      label: (
        <span>
          {resource.code}
          <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
            {isDynamicResource(resource) ? '本机 Skill' : (RESOURCE_KIND_LABELS[resource.kind] ?? resource.kind)}
            {resource.description ? ` · ${resource.description}` : ''}
          </Text>
        </span>
      ),
    }));
    const granted = new Set(editing ? roleResourceCodes(editing) : []);
    const missing = [...granted].filter((code) => !known.has(code)).map((code) => ({
      value: code,
      label: <Text type="danger">{code}（不在当前资源列表里）</Text>,
    }));
    return [...listed, ...missing];
  }, [resources, editing]);

  return (
    <EditorModal
      open={open}
      title={editing ? `编辑角色 · ${editing.code}` : '新建角色'}
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      note="角色的资源分配保存后，持有它的会话即时按新范围授权。"
    >
      <Form
        form={form}
        layout="vertical"
        clearOnDestroy
        initialValues={
          editing
            ? { code: editing.code, name: editing.name, description: editing.description ?? '', resources: roleResourceCodes(editing) }
            : { resources: [] }
        }
        onFinish={submit}
      >
        <Form.Item name="code" label="代码" validateFirst rules={RULES.code} extra={editing ? undefined : '唯一标识，创建后不可修改。'}>
          <Input disabled={Boolean(editing)} />
        </Form.Item>
        <Form.Item name="name" label="名称" validateFirst rules={RULES.name}>
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item name="description" label="说明" validateFirst rules={RULES.freeText}>
          <Input.TextArea rows={2} maxLength={500} />
        </Form.Item>
        <Form.Item
          name="resources"
          label="可用资源"
          extra="只能引用当前资源列表里有的项；不分配任何资源的角色只允许对话和整理。"
        >
          <Select
            mode="multiple"
            showSearch
            optionFilterProp="label"
            // Tags show the code alone; the richer label (kind, description) is for the dropdown.
            optionLabelProp="value"
            options={options}
            placeholder="选择这个角色可以使用的资源"
          />
        </Form.Item>
      </Form>
    </EditorModal>
  );
}

export function RolesPage() {
  const { message } = App.useApp();
  const list = useConfigList(api.roles);
  const resources = useConfigItems(api.resources);
  // Fallback for the delete hint when a row does not say which accounts use it.
  const accounts = useConfigItems(api.accounts);
  const usedByAccounts = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const account of accounts.items) {
      for (const code of new Set([...accountRoles(account), accountDefaultRole(account) ?? ''])) {
        if (code) map.set(code, [...(map.get(code) ?? []), account.name || account.code]);
      }
    }
    return map;
  }, [accounts.items]);
  const editor = useDrawerSelection<RoleConfig | null>();
  const remove = useMutation(async (code: string) => {
    await api.deleteRole(code);
  });
  const [removing, setRemoving] = useState<string>();
  const [actionError, setActionError] = useState<Error>();
  const current = editor.current;

  const handleDelete = async (row: RoleConfig): Promise<void> => {
    setRemoving(row.code);
    setActionError(undefined);
    const result = await remove.run(row.code);
    setRemoving(undefined);
    if (result.ok) {
      message.success(`已删除角色 ${row.code}`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  /** Why the backend will refuse to delete this role, when that is already visible here. */
  const deleteReason = (row: RoleConfig): string | null => {
    const sessions = row.sessions ?? 0;
    if (row.accounts !== undefined || row.isDefaultFor !== undefined) {
      const by = [...new Set([...(row.accounts ?? []), ...(row.isDefaultFor ?? [])])];
      if (by.length > 0) return `已分配给账号 ${by.join('、')}，先在这些账号里改用其他角色再删除`;
    } else {
      const by = usedByAccounts.get(row.code) ?? [];
      if (by.length > 0) return `已分配给账号 ${by.join('、')}，先在这些账号里改用其他角色再删除`;
    }
    return sessions > 0 ? `有 ${sessions} 个会话单独指定了这个角色，先把这些会话改为继承或其他角色再删除` : null;
  };

  const columns: Columns<RoleConfig> = [
    {
      title: '代码',
      dataIndex: 'code',
      render: (value: string, row: RoleConfig) => (
        <RecordLink onClick={() => editor.open(row)} title="编辑角色">
          {value}
        </RecordLink>
      ),
    },
    { title: '名称', dataIndex: 'name', ellipsis: true, render: (value: string) => value || '—' },
    { title: '说明', dataIndex: 'description', ellipsis: true, render: (value: string | null | undefined) => value || '—' },
    {
      title: '可用资源',
      key: 'resources',
      render: (_: unknown, row: RoleConfig) => {
        const codes = roleResourceCodes(row);
        if (codes.length === 0) return <Text type="secondary">无（仅对话和整理）</Text>;
        const known = resources.error ? null : new Set(resources.items.map((item) => item.code));
        return (
          <Space wrap size={[4, 4]}>
            {codes.map((code) => (
              <Tag key={code} color={known && !known.has(code) ? 'red' : 'blue'} title={resources.items.find((item) => item.code === code)?.description}>
                {code}
                {known && !known.has(code) ? '（不存在）' : ''}
              </Tag>
            ))}
          </Space>
        );
      },
    },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: RoleConfig) => {
        const reason = deleteReason(row);
        return (
          <Space size={0}>
            <RowAction label="编辑" onClick={() => editor.open(row)} />
            <ConfirmRowAction
              label="删除"
              danger
              title="删除这个角色？"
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
        title="角色"
        description="角色把资源打包后授予会话；Bot 的默认角色和单会话的角色都在此基础上分配。授权即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => editor.open(null)}>
              新建角色
            </Button>
            <RefreshButton loading={list.loading} onClick={list.reload} />
          </>
        }
      />
      {list.error && <LoadError error={list.error} onRetry={list.reload} />}
      {resources.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="资源列表加载失败"
          description={`${resources.error.message} 角色仍可编辑，但暂时不能增选资源。`}
          action={
            <Button size="small" onClick={resources.reload}>
              重试
            </Button>
          }
        />
      )}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<RoleConfig>
        rowKey="code"
        columns={columns}
        dataSource={list.items}
        loading={list.loading}
        pagination={tablePagination(list.total, list.page, list.pageSize)}
        onChange={(pagination) => list.onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={list.error ? '数据未加载，请先重试' : '还没有配置角色'} />,
        }}
      />
      {current !== undefined && (
        <RoleEditor
          key={current?.code ?? 'new'}
          open={editor.isOpen}
          editing={current}
          resources={resources.items}
          onClose={editor.close}
          onSaved={list.reload}
        />
      )}
    </>
  );
}
