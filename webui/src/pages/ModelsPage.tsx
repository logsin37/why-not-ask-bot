import { PlusOutlined } from '@ant-design/icons';
import { App, Button, Empty, Form, Input, Space, Table, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useState } from 'react';
import { api } from '../api';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { EditorModal, EditorProps, RULES, SecretField } from '../components/ConfigEditor';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { ConfiguredTag } from '../components/Tags';
import { modelHasKey, useConfigItems, useConfigList } from '../configData';
import { useDrawerSelection, useMutation } from '../hooks';
import { tablePagination } from '../pagination';
import type { ModelConfig, ModelUpdateInput } from '../types';

const { Text } = Typography;

interface ModelFormValues {
  code: string;
  name: string;
  baseUrl: string;
  modelId: string;
  apiKey?: string;
}

function toUpdate(values: ModelFormValues): ModelUpdateInput {
  const input: ModelUpdateInput = {
    name: values.name.trim(),
    baseUrl: values.baseUrl.trim(),
    modelId: values.modelId.trim(),
  };
  // Blank keeps the stored key: the field is left out of the body entirely.
  const apiKey = values.apiKey?.trim();
  if (apiKey) input.apiKey = apiKey;
  return input;
}

/**
 * The API origin the way the backend compares it (protocol, host and effective port, case-insensitive; the path
 * does not count). A value the browser cannot parse is returned as typed, so it reads as a change until corrected.
 */
function apiOrigin(value: string | undefined): string {
  const text = (value ?? '').trim();
  try {
    return new URL(text).origin;
  } catch {
    return text;
  }
}

function ModelEditor({ open, editing, onClose, onSaved }: EditorProps<ModelConfig>) {
  const { message } = App.useApp();
  const [form] = Form.useForm<ModelFormValues>();
  const baseUrl = Form.useWatch('baseUrl', form);
  // The stored key is never sent to a different API origin: a changed origin needs the key typed again. The
  // backend refuses the save otherwise; a path change under the same origin keeps the stored key.
  const sourceChanged = editing !== null && apiOrigin(baseUrl) !== apiOrigin(editing.baseUrl);
  const save = useMutation(async (values: ModelFormValues) => {
    if (editing) {
      await api.updateModel(editing.code, toUpdate(values));
    } else {
      await api.createModel({
        code: values.code.trim(),
        name: values.name.trim(),
        baseUrl: values.baseUrl.trim(),
        modelId: values.modelId.trim(),
        apiKey: values.apiKey?.trim() ?? '',
      });
    }
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: ModelFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    form.resetFields();
    const code = editing?.code ?? values.code.trim();
    message.success(editing ? `模型 ${code} 已更新，即时生效` : `模型 ${code} 已创建`);
    onClose();
    onSaved();
  };

  return (
    <EditorModal
      open={open}
      title={editing ? `编辑模型 · ${editing.code}` : '新建模型'}
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      note="模型配置保存后即时生效。API Key 加密保存、只写入不回显；更换接口来源（协议、主机或端口）后须重新填写 API Key，已保存的 Key 不会发往新的来源，同一来源下改路径可以沿用。"
    >
      <Form
        form={form}
        layout="vertical"
        clearOnDestroy
        preserve={false}
        onFinish={submit}
        initialValues={editing ? { code: editing.code, name: editing.name, baseUrl: editing.baseUrl, modelId: editing.modelId } : undefined}
      >
        <Form.Item
          name="code"
          label="代码"
          validateFirst
          rules={RULES.code}
          extra={editing ? undefined : '唯一标识，创建后不可修改。程序在接口地址后追加 /chat/completions。'}
        >
          <Input disabled={Boolean(editing)} placeholder="如 deepseek" />
        </Form.Item>
        <Form.Item name="name" label="名称" validateFirst rules={RULES.name}>
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item name="baseUrl" label="接口地址（baseUrl）" validateFirst rules={RULES.baseUrl}>
          <Input placeholder="https://api.example.com" />
        </Form.Item>
        <Form.Item name="modelId" label="模型 ID（modelId）" validateFirst rules={RULES.modelId}>
          <Input placeholder="如 deepseek-flash" />
        </Form.Item>
        <SecretField
          name="apiKey"
          label="API Key"
          configured={editing ? modelHasKey(editing) : undefined}
          required={!editing || sourceChanged}
          requiredMessage="接口来源变了，请重新填写 API Key"
          extra={sourceChanged ? '接口来源（协议、主机或端口）与保存时不同：已保存的 Key 不会发往新的来源，请重新填写。' : undefined}
          dependsOn={['baseUrl']}
        />
      </Form>
    </EditorModal>
  );
}

export function ModelsPage() {
  const { message } = App.useApp();
  const list = useConfigList(api.models);
  // Only to say why a model cannot be deleted; the backend stays the authority.
  const reviewers = useConfigItems(api.intentReviewers);
  const editor = useDrawerSelection<ModelConfig | null>();
  const remove = useMutation(async (code: string) => {
    await api.deleteModel(code);
  });
  const [removing, setRemoving] = useState<string>();
  const [actionError, setActionError] = useState<Error>();
  const current = editor.current;
  /** Intent reviewers that use this model; empty while their list could not be read. */
  const usedBy = (code: string): string[] =>
    reviewers.error ? [] : reviewers.items.filter((item) => item.modelCode === code).map((item) => item.code);

  const handleDelete = async (row: ModelConfig): Promise<void> => {
    setRemoving(row.code);
    setActionError(undefined);
    const result = await remove.run(row.code);
    setRemoving(undefined);
    if (result.ok) {
      message.success(`已删除模型 ${row.code}`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  const columns: Columns<ModelConfig> = [
    {
      title: '代码',
      dataIndex: 'code',
      render: (value: string, row: ModelConfig) => (
        <RecordLink onClick={() => editor.open(row)} title="编辑模型">
          {value}
        </RecordLink>
      ),
    },
    { title: '名称', dataIndex: 'name', ellipsis: true, render: (value: string) => value || '—' },
    {
      title: '接口地址',
      dataIndex: 'baseUrl',
      ellipsis: true,
      render: (value: string) => (value ? <Text className="mono">{value}</Text> : '—'),
    },
    { title: '模型 ID', dataIndex: 'modelId', ellipsis: true, render: (value: string) => (value ? <Text code>{value}</Text> : '—') },
    { title: 'API Key', key: 'apiKey', render: (_: unknown, row: ModelConfig) => <ConfiguredTag ok={modelHasKey(row)} /> },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: ModelConfig) => (
        <Space size={0}>
          <RowAction label="编辑" onClick={() => editor.open(row)} />
          <ConfirmRowAction
            label="删除"
            danger
            title="删除这个模型？"
            description={`${row.code} 删除后不可恢复。`}
            loading={removing === row.code}
            disabled={usedBy(row.code).length > 0}
            disabledReason={`意图审核器 ${usedBy(row.code).join('、')} 正在使用这个模型，先换成其他模型再删除`}
            onConfirm={() => void handleDelete(row)}
          />
        </Space>
      ),
    },
  ];

  return (
    <>
      <PageHeader
        title="模型对接"
        description="供意图审核器调用的模型接口；API Key 加密保存、只写入不回显，保存后即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => editor.open(null)}>
              新建模型
            </Button>
            <RefreshButton loading={list.loading} onClick={list.reload} />
          </>
        }
      />
      {list.error && <LoadError error={list.error} onRetry={list.reload} />}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<ModelConfig>
        rowKey="code"
        columns={columns}
        dataSource={list.items}
        loading={list.loading}
        pagination={tablePagination(list.total, list.page, list.pageSize)}
        onChange={(pagination) => list.onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={list.error ? '数据未加载，请先重试' : '还没有配置模型'} />,
        }}
      />
      {current !== undefined && (
        <ModelEditor key={current?.code ?? 'new'} open={editor.isOpen} editing={current} onClose={editor.close} onSaved={list.reload} />
      )}
    </>
  );
}
