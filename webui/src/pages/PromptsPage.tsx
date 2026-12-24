import { PlusOutlined } from '@ant-design/icons';
import { App, Button, Empty, Form, Input, Select, Space, Table, Tag, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useState } from 'react';
import { api } from '../api';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { EditorModal, EditorProps, RULES } from '../components/ConfigEditor';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { MarkdownPreviewButton } from '../components/Markdown';
import { promptScene, useConfigItems, useConfigList } from '../configData';
import { own } from '../format';
import { useDrawerSelection, useMutation } from '../hooks';
import { PROMPT_SCENES, PROMPT_SCENE_OPTIONS } from '../labels';
import { tablePagination } from '../pagination';
import type { PromptConfig, PromptScene } from '../types';

const { Text } = Typography;

const MONOSPACE = { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace', fontSize: 13 } as const;

interface PromptFormValues {
  code: string;
  scene: PromptScene;
  name: string;
  content: string;
}

function PromptEditor({ open, editing, onClose, onSaved }: EditorProps<PromptConfig>) {
  const { message } = App.useApp();
  const [form] = Form.useForm<PromptFormValues>();
  const save = useMutation(async (values: PromptFormValues) => {
    // The content is sent exactly as typed: indentation is part of a prompt.
    const input = { name: values.name.trim(), content: values.content };
    // The scene is chosen when the prompt is created and cannot change afterwards, so an update leaves it out.
    if (editing) await api.updatePrompt(editing.code, input);
    else await api.createPrompt({ ...input, code: values.code.trim(), scene: values.scene });
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: PromptFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    const code = editing?.code ?? values.code.trim();
    message.success(editing ? `提示词 ${code} 已更新，即时生效` : `提示词 ${code} 已创建`);
    onClose();
    onSaved();
  };

  return (
    <EditorModal
      open={open}
      width={760}
      title={editing ? `编辑提示词 · ${editing.code}` : '新建提示词'}
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      note={
        editing?.isDefault
          ? '这是内置的默认提示词：可以修改，也可以在列表里恢复出厂内容。修改只影响新的审核。'
          : '提示词保存后即时生效；之后的审核或回复按新的内容进行。'
      }
    >
      <Form
        form={form}
        layout="vertical"
        clearOnDestroy
        preserve={false}
        onFinish={submit}
        initialValues={
          editing ? { code: editing.code, scene: promptScene(editing) || undefined, name: editing.name, content: editing.content } : undefined
        }
      >
        <Form.Item
          name="code"
          label="代码"
          validateFirst
          rules={RULES.code}
          extra={editing ? undefined : '唯一标识，创建后不可修改。'}
        >
          <Input disabled={Boolean(editing)} />
        </Form.Item>
        <Form.Item
          name="scene"
          label="场景"
          rules={[{ required: true, message: '请选择场景' }]}
          extra={
            editing
              ? '场景在创建时确定，之后不能修改。'
              : '决定用途：意图审核器选用「意图审核」，Bot 的回复风格选用「回复风格」。创建后不能修改。'
          }
        >
          <Select options={PROMPT_SCENE_OPTIONS} disabled={Boolean(editing)} placeholder="选择场景" />
        </Form.Item>
        <Form.Item name="name" label="名称" validateFirst rules={RULES.name}>
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item
          name="content"
          label="内容"
          rules={[{ required: true, whitespace: true, message: '请填写提示词内容' }, { max: 200_000, message: '最长 200000 个字符' }]}
          extra="完整的系统提示词，按原文保存。"
        >
          <Input.TextArea rows={14} style={MONOSPACE} />
        </Form.Item>
      </Form>
    </EditorModal>
  );
}

type Pending = { code: string; action: 'delete' | 'restore' };

export function PromptsPage() {
  const { message } = App.useApp();
  const list = useConfigList(api.prompts);
  // Only to say why a prompt cannot be deleted; the backend stays the authority.
  const reviewers = useConfigItems(api.intentReviewers);
  const accounts = useConfigItems(api.accounts);
  const editor = useDrawerSelection<PromptConfig | null>();
  const remove = useMutation(async (code: string) => {
    await api.deletePrompt(code);
  });
  const restore = useMutation(async (code: string) => {
    await api.restorePrompt(code);
  });
  const [pending, setPending] = useState<Pending>();
  const [actionError, setActionError] = useState<Error>();
  const current = editor.current;

  /** Why the backend will refuse to delete this prompt, when that is already visible here. */
  const deleteReason = (row: PromptConfig): string | null => {
    if (row.isDefault) return '默认提示词不能删除，可以编辑或恢复默认内容';
    // An empty list while a list could not be read: the backend still refuses the delete.
    const reviewing = reviewers.error ? [] : reviewers.items.filter((item) => item.promptCode === row.code).map((item) => item.code);
    if (reviewing.length > 0) return `意图审核器 ${reviewing.join('、')} 正在使用这个提示词，先换成其他提示词再删除`;
    const styled = accounts.error
      ? []
      : accounts.items.filter((item) => item.replyStylePromptCode === row.code).map((item) => item.name || item.code);
    if (styled.length > 0) return `机器人 ${styled.join('、')} 把它设为回复风格，先换成其他提示词再删除`;
    return null;
  };

  const handleDelete = async (row: PromptConfig): Promise<void> => {
    setPending({ code: row.code, action: 'delete' });
    setActionError(undefined);
    const result = await remove.run(row.code);
    setPending(undefined);
    if (result.ok) {
      message.success(`已删除提示词 ${row.code}`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  const handleRestore = async (row: PromptConfig): Promise<void> => {
    setPending({ code: row.code, action: 'restore' });
    setActionError(undefined);
    const result = await restore.run(row.code);
    setPending(undefined);
    if (result.ok) {
      message.success(`提示词 ${row.code} 已恢复为出厂内容，即时生效`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  const columns: Columns<PromptConfig> = [
    {
      title: '代码',
      dataIndex: 'code',
      render: (value: string, row: PromptConfig) => (
        <RecordLink onClick={() => editor.open(row)} title="编辑提示词">
          {value}
        </RecordLink>
      ),
    },
    { title: '名称', dataIndex: 'name', ellipsis: true, render: (value: string) => value || '—' },
    {
      title: '场景',
      key: 'scene',
      render: (_: unknown, row: PromptConfig) => {
        const scene = promptScene(row);
        const spec = own(PROMPT_SCENES, scene);
        // The code follows the name, so a scene without a label yet stays tellable from the others.
        return scene ? <Tag color={spec?.color}>{spec ? `${spec.text}（${scene}）` : scene}</Tag> : <Tag>—</Tag>;
      },
    },
    {
      title: '类型',
      dataIndex: 'isDefault',
      render: (value: boolean) => (value === true ? <Tag color="blue">默认</Tag> : <Tag>自定义</Tag>),
    },
    {
      title: '内容',
      key: 'content',
      render: (_: unknown, row: PromptConfig) => (
        <Space size={4}>
          <Text type="secondary" ellipsis style={{ maxWidth: 240 }}>
            {row.content}
          </Text>
          <MarkdownPreviewButton
            label="预览提示词"
            title={`提示词 · ${row.code}`}
            load={async () => ({ markdown: row.content })}
            emptyText="提示词内容为空"
          />
        </Space>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: PromptConfig) => {
        const reason = deleteReason(row);
        return (
          <Space size={0}>
            <RowAction label="编辑" onClick={() => editor.open(row)} />
            {row.isDefault ? (
              <ConfirmRowAction
                label="恢复默认"
                title="恢复出厂内容？"
                description={`${row.code} 当前的修改会被内置内容覆盖。`}
                loading={pending?.code === row.code && pending.action === 'restore'}
                onConfirm={() => void handleRestore(row)}
              />
            ) : null}
            <ConfirmRowAction
              label="删除"
              danger
              title="删除这个提示词？"
              description={`${row.code} 删除后不可恢复。`}
              loading={pending?.code === row.code && pending.action === 'delete'}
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
        title="提示词"
        description="意图审核器和 Bot 回复风格使用的提示词，按场景区分：新建时选择「意图审核」或「回复风格」，创建后场景不能修改。内置的默认提示词不能删除，可以修改和恢复；保存后即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => editor.open(null)}>
              新建提示词
            </Button>
            <RefreshButton loading={list.loading} onClick={list.reload} />
          </>
        }
      />
      {list.error && <LoadError error={list.error} onRetry={list.reload} />}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<PromptConfig>
        rowKey="code"
        columns={columns}
        dataSource={list.items}
        loading={list.loading}
        pagination={tablePagination(list.total, list.page, list.pageSize)}
        onChange={(pagination) => list.onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={list.error ? '数据未加载，请先重试' : '还没有提示词'} />,
        }}
      />
      {current !== undefined && (
        <PromptEditor key={current?.code ?? 'new'} open={editor.isOpen} editing={current} onClose={editor.close} onSaved={list.reload} />
      )}
    </>
  );
}
