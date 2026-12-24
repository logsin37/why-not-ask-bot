import { PlusOutlined } from '@ant-design/icons';
import { Alert, App, Button, Empty, Form, Input, InputNumber, Space, Table, Tag, Tooltip, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { EditorModal, EditorProps, RULES, SuggestSelect, optionLabel, withMissing, type Suggestion } from '../components/ConfigEditor';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { modelHasKey, promptScene, useConfigItems, useConfigList, type ConfigItems } from '../configData';
import { formatNumber } from '../format';
import { useDrawerSelection, useMutation } from '../hooks';
import { titledCode } from '../labels';
import { navigate } from '../router';
import { tablePagination } from '../pagination';
import type { IntentReviewerConfig, IntentReviewerUpdateInput, ModelConfig, PromptConfig } from '../types';

const { Text } = Typography;

/** The only scene a review prompt can have. */
const REVIEW_SCENE = 'intent_review';

interface ReviewerFormValues {
  code: string;
  name: string;
  modelCode?: string;
  promptCode?: string;
  timeout: number;
}

/** Models without a stored key are listed but not selectable: the backend refuses them for the review. */
function modelOptions(models: ModelConfig[], current: string | null | undefined): Suggestion[] {
  return withMissing(
    models.map((model) => {
      const hasKey = modelHasKey(model);
      return {
        value: model.code,
        label: optionLabel(
          titledCode(model.code, model.name),
          hasKey ? model.modelId : `${model.modelId} · 尚未填写 API Key，不能用于审核`,
        ),
        search: `${model.code} ${model.name} ${model.modelId}`,
        disabled: !hasKey,
      };
    }),
    current,
  );
}

/** Only prompts of the review scene can be reviewed with. */
function promptOptions(prompts: PromptConfig[], current: string | null | undefined): Suggestion[] {
  return withMissing(
    prompts
      .filter((prompt) => promptScene(prompt) === REVIEW_SCENE)
      .map((prompt) => ({
        value: prompt.code,
        label: optionLabel(`${titledCode(prompt.code, prompt.name)}${prompt.isDefault ? ' · 默认' : ''}`, prompt.content),
        search: `${prompt.code} ${prompt.name}`,
      })),
    current,
  );
}

/** The list behind one selector could not be read: say which, and that typing a code still works. */
function ListWarning({ error, noun, truncated, onRetry }: { error?: Error; noun: string; truncated: boolean; onRetry: () => void }) {
  if (error) {
    return (
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 16 }}
        message={`${noun}列表加载失败`}
        description={`${error.message} 也可以直接填写代码。`}
        action={
          <Button size="small" onClick={onRetry}>
            重试
          </Button>
        }
      />
    );
  }
  if (truncated) {
    return <Alert type="warning" showIcon style={{ marginBottom: 16 }} message={`${noun}列表只加载了前 100 项，找不到时可以直接填写代码。`} />;
  }
  return null;
}

/** A referenced model or prompt by name and code; a code missing from the loaded list is flagged red. */
function RefTag({ code, names, known }: { code: string; names: Map<string, string>; known: Set<string> | null }) {
  return (
    <Tag color={known && !known.has(code) ? 'red' : 'blue'}>
      {titledCode(code, names.get(code))}
      {known && !known.has(code) ? '（不存在）' : ''}
    </Tag>
  );
}

/** Whether the reviewer can review: its model needs a stored API Key. */
function ReadyTag({ ready }: { ready: boolean | undefined }) {
  if (ready === undefined) return <>—</>;
  return ready ? (
    <Tag color="success">就绪</Tag>
  ) : (
    <Tooltip title="所选模型还没有填写 API Key，审核不会放行">
      <Tag color="warning">未就绪</Tag>
    </Tooltip>
  );
}

/** Name by code and the known codes; `known` is null while the list is unavailable, so no code is flagged. */
function index(items: Array<{ code: string; name: string }>, unavailable: boolean) {
  return {
    names: new Map(items.map((item) => [item.code, item.name])),
    known: unavailable ? null : new Set(items.map((item) => item.code)),
  };
}

function ReviewerEditor({
  open,
  editing,
  models,
  prompts,
  onClose,
  onSaved,
}: EditorProps<IntentReviewerConfig> & { models: ConfigItems<ModelConfig>; prompts: ConfigItems<PromptConfig> }) {
  const { message } = App.useApp();
  const [form] = Form.useForm<ReviewerFormValues>();
  const save = useMutation(async (values: ReviewerFormValues) => {
    const input: IntentReviewerUpdateInput = {
      name: values.name.trim(),
      modelCode: values.modelCode?.trim() ?? '',
      promptCode: values.promptCode?.trim() ?? '',
      timeout: values.timeout,
    };
    if (editing) await api.updateIntentReviewer(editing.code, input);
    else await api.createIntentReviewer({ ...input, code: values.code.trim() });
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: ReviewerFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    const code = editing?.code ?? values.code.trim();
    message.success(editing ? `意图审核器 ${code} 已更新，即时生效` : `意图审核器 ${code} 已创建`);
    onClose();
    onSaved();
  };

  const noModels = !models.loading && models.items.length === 0 && !models.error;
  const noPrompts = !prompts.loading && prompts.items.every((prompt) => promptScene(prompt) !== REVIEW_SCENE) && !prompts.error;

  return (
    <EditorModal
      open={open}
      title={editing ? `编辑意图审核器 · ${editing.code}` : '新建意图审核器'}
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      note="审核器保存后即时生效；选用它的 Bot 和会话，之后的审核按新的模型、提示词和超时进行。"
    >
      <ListWarning error={models.error} noun="模型" truncated={models.truncated} onRetry={models.reload} />
      <ListWarning error={prompts.error} noun="提示词" truncated={prompts.truncated} onRetry={prompts.reload} />
      <Form
        form={form}
        layout="vertical"
        clearOnDestroy
        initialValues={
          editing
            ? { code: editing.code, name: editing.name, modelCode: editing.modelCode, promptCode: editing.promptCode, timeout: editing.timeout }
            : undefined
        }
        onFinish={submit}
      >
        <Form.Item name="code" label="代码" validateFirst rules={RULES.code} extra={editing ? undefined : '唯一标识，创建后不可修改。'}>
          <Input disabled={Boolean(editing)} />
        </Form.Item>
        <Form.Item name="name" label="名称" validateFirst rules={RULES.name}>
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item
          name="modelCode"
          label="审核模型"
          rules={[{ required: true, whitespace: true, message: '请选择或填写模型代码' }]}
          extra={
            <span>
              在「模型对接」里维护；只有已填写 API Key 的模型可以选用。
              {noModels ? (
                <Button type="link" size="small" style={{ padding: 0 }} onClick={() => navigate('/models')}>
                  去配置模型
                </Button>
              ) : null}
            </span>
          }
        >
          <SuggestSelect
            options={modelOptions(models.items, editing?.modelCode)}
            placeholder={models.loading ? '正在加载模型…' : '选择或填写模型代码'}
            allowClear={false}
          />
        </Form.Item>
        <Form.Item
          name="promptCode"
          label="审核提示词"
          rules={[{ required: true, whitespace: true, message: '请选择或填写提示词代码' }]}
          extra={
            <span>
              在「提示词」里维护，场景须为「意图审核」。
              {noPrompts ? (
                <Button type="link" size="small" style={{ padding: 0 }} onClick={() => navigate('/prompts')}>
                  去配置提示词
                </Button>
              ) : null}
            </span>
          }
        >
          <SuggestSelect
            options={promptOptions(prompts.items, editing?.promptCode)}
            placeholder={prompts.loading ? '正在加载提示词…' : '选择或填写提示词代码'}
            allowClear={false}
          />
        </Form.Item>
        <Form.Item
          name="timeout"
          label="超时（秒）"
          validateFirst
          rules={RULES.timeout}
          extra="超过这个时间审核按失败处理，请求不会被派发。"
        >
          <InputNumber min={1} max={120} step={1} addonAfter="秒" style={{ width: '100%' }} />
        </Form.Item>
      </Form>
    </EditorModal>
  );
}

export function IntentReviewPage() {
  const { message } = App.useApp();
  const list = useConfigList(api.intentReviewers);
  const models = useConfigItems(api.models);
  const prompts = useConfigItems(api.prompts);
  const accounts = useConfigItems(api.accounts);
  const modelsIndex = useMemo(() => index(models.items, models.loading || Boolean(models.error)), [models.items, models.loading, models.error]);
  const promptsIndex = useMemo(
    () => index(prompts.items, prompts.loading || Boolean(prompts.error)),
    [prompts.items, prompts.loading, prompts.error],
  );
  // Bots that name a reviewer as their default, for the delete hint.
  const usedByAccounts = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const account of accounts.items) {
      const code = account.defaultReviewerCode;
      if (code) map.set(code, [...(map.get(code) ?? []), account.name || account.code]);
    }
    return map;
  }, [accounts.items]);
  const editor = useDrawerSelection<IntentReviewerConfig | null>();
  const remove = useMutation(async (code: string) => {
    await api.deleteIntentReviewer(code);
  });
  const [removing, setRemoving] = useState<string>();
  const [actionError, setActionError] = useState<Error>();
  const current = editor.current;

  const handleDelete = async (row: IntentReviewerConfig): Promise<void> => {
    setRemoving(row.code);
    setActionError(undefined);
    const result = await remove.run(row.code);
    setRemoving(undefined);
    if (result.ok) {
      message.success(`已删除意图审核器 ${row.code}`);
      list.reload();
    } else {
      setActionError(result.error);
    }
  };

  /** Why the backend will refuse to delete this reviewer, when that is already visible here. */
  const deleteReason = (row: IntentReviewerConfig): string | null => {
    const by = usedByAccounts.get(row.code) ?? [];
    if (by.length > 0) return `已设为机器人 ${by.join('、')} 的默认审核器，先在这些机器人里改用其他审核器再删除`;
    if (row.sessions > 0) return `有 ${row.sessions} 个会话单独指定了此审核器，请先更改会话配置`;
    return null;
  };

  const columns: Columns<IntentReviewerConfig> = [
    {
      title: '代码',
      dataIndex: 'code',
      render: (value: string, row: IntentReviewerConfig) => (
        <RecordLink onClick={() => editor.open(row)} title="编辑意图审核器">
          {value}
        </RecordLink>
      ),
    },
    { title: '名称', dataIndex: 'name', ellipsis: true, render: (value: string) => value || '—' },
    {
      title: '模型',
      dataIndex: 'modelCode',
      render: (value: string) => <RefTag code={value} names={modelsIndex.names} known={modelsIndex.known} />,
    },
    {
      title: '提示词',
      dataIndex: 'promptCode',
      render: (value: string) => <RefTag code={value} names={promptsIndex.names} known={promptsIndex.known} />,
    },
    { title: '超时', dataIndex: 'timeout', align: 'end', render: (value: number) => `${formatNumber(value)} 秒` },
    { title: '状态', dataIndex: 'ready', render: (value: boolean | undefined) => <ReadyTag ready={value} /> },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: IntentReviewerConfig) => {
        const reason = deleteReason(row);
        return (
          <Space size={0}>
            <RowAction label="编辑" onClick={() => editor.open(row)} />
            <ConfirmRowAction
              label="删除"
              danger
              title="删除这个意图审核器？"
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
        title="意图审核器"
        description="入站请求派发前的安全审核由审核器完成：每个审核器是一组模型、提示词和超时。在这里维护可用的审核器，再到机器人管理和会话详情里选用；保存后即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => editor.open(null)}>
              新建审核器
            </Button>
            <RefreshButton loading={list.loading} onClick={list.reload} />
          </>
        }
      />
      {list.error && <LoadError error={list.error} onRetry={list.reload} />}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<IntentReviewerConfig>
        rowKey="code"
        columns={columns}
        dataSource={list.items}
        loading={list.loading}
        pagination={tablePagination(list.total, list.page, list.pageSize)}
        onChange={(pagination) => list.onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={list.error ? '数据未加载，请先重试' : '还没有配置意图审核器'} />,
        }}
      />
      {current !== undefined && (
        <ReviewerEditor
          key={current?.code ?? 'new'}
          open={editor.isOpen}
          editing={current}
          models={models}
          prompts={prompts}
          onClose={editor.close}
          onSaved={list.reload}
        />
      )}
    </>
  );
}
