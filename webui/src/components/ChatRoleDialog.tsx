import { Alert, App, Button, Form, Input, Select, Typography } from 'antd';
import { useEffect, useMemo } from 'react';
import { api } from '../api';
import { accountRoles, useConfigItems } from '../configData';
import { useMutation } from '../hooks';
import { CHAT_TYPE_LABELS } from '../labels';
import type { ChatRoleInput, ChatRoleResult } from '../types';
import { EditorModal, RULES } from './ConfigEditor';

const { Text } = Typography;

interface ChatRoleFormValues {
  accountId: string;
  chatType: ChatRoleInput['chatType'];
  chatId: string;
  roleCode: string;
}

const CHAT_TYPE_OPTIONS = Object.entries(CHAT_TYPE_LABELS).map(([value, label]) => ({ value, label }));

/** `名称（代码）`, or the code alone when the name is missing or the same. */
function titled(code: string, name?: string | null): string {
  return name && name !== code ? `${name}（${code}）` : code;
}

/**
 * Assigns a role to a chat that may not have appeared yet: the Bot, the chat type and the WeCom ID say which
 * chat it is. Only roles the selected Bot may hand out can be chosen; the backend answers with the session
 * this maps to. Inheriting the Bot default stays in the session detail, where the session already exists.
 */
export function ChatRoleDialog({
  open,
  onClose,
  onSaved,
}: {
  open: boolean;
  onClose: () => void;
  /** Called with the session the backend answered after the assignment was stored. */
  onSaved: (result: ChatRoleResult) => void;
}) {
  const { message } = App.useApp();
  const [form] = Form.useForm<ChatRoleFormValues>();
  const accounts = useConfigItems(api.accounts);
  const roles = useConfigItems(api.roles);
  const accountId = Form.useWatch('accountId', form);
  const chatType = Form.useWatch('chatType', form) ?? 'single';
  const account = useMemo(() => accounts.items.find((item) => item.code === accountId), [accounts.items, accountId]);

  const save = useMutation(async (values: ChatRoleFormValues): Promise<ChatRoleResult> => {
    const input: ChatRoleInput = { accountId: values.accountId, chatType: values.chatType, chatId: values.chatId.trim(), roleCode: values.roleCode };
    return api.setChatRole(input);
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: ChatRoleFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    form.resetFields();
    const name = roles.items.find((role) => role.code === values.roleCode)?.name;
    message.success(`已为 ${CHAT_TYPE_LABELS[values.chatType]} ${values.chatId.trim()} 指定角色 ${titled(values.roleCode, name)}，即时生效`);
    onClose();
    onSaved(result.value);
  };

  const accountOptions = accounts.items.map((item) => ({ value: item.code, label: titled(item.code, item.name) }));
  // Only what the selected Bot may hand out; nothing else is offered.
  const granted = account ? accountRoles(account) : [];
  const roleOptions = roles.items
    .filter((role) => granted.includes(role.code))
    .map((role) => ({ value: role.code, label: titled(role.code, role.name) }));
  const unavailable = Boolean(accounts.error);
  const noRoles = Boolean(account) && granted.length === 0;

  return (
    <EditorModal
      open={open}
      title="指定会话角色"
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      okText="指定"
      note="给还没出现过的私聊或群聊预先指定角色；会话第一次出现时就按它生效，之后仍可在会话详情里改为继承。"
    >
      {accounts.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="账号配置加载失败"
          description={`${accounts.error.message} 暂时无法指定会话角色。`}
          action={
            <Button size="small" onClick={accounts.reload}>
              重试
            </Button>
          }
        />
      )}
      {accounts.truncated && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="账号列表只加载了前 100 项，后面的账号暂时无法选择。" />
      )}
      {roles.error && (
        <Text type="secondary" style={{ display: 'block', marginBottom: 8, fontSize: 12 }}>
          角色名称未能加载（{roles.error.message}），暂以代码显示。
        </Text>
      )}
      <Form form={form} layout="vertical" clearOnDestroy initialValues={{ chatType: 'single' }} onFinish={submit}>
        <Form.Item name="accountId" label="机器人账号" rules={[{ required: true, message: '请选择账号' }]} extra="只能选择这个账号可用的角色。">
          <Select showSearch optionFilterProp="label" options={accountOptions} placeholder="选择账号" loading={accounts.loading} disabled={unavailable} />
        </Form.Item>
        <Form.Item name="chatType" label="会话类型" rules={[{ required: true, message: '请选择会话类型' }]}>
          <Select options={CHAT_TYPE_OPTIONS} />
        </Form.Item>
        <Form.Item
          name="chatId"
          label={chatType === 'group' ? '群 ID（chatId）' : '企微用户 ID（chatId）'}
          validateFirst
          rules={RULES.platformId}
          extra={chatType === 'group' ? '企业微信群的 ID；可用「识别ID」或在群聊记录里查看。' : '发消息人的企业微信用户 ID；可用「识别ID」或在会话记录里查看。'}
        >
          <Input maxLength={256} />
        </Form.Item>
        <Form.Item
          name="roleCode"
          label="角色"
          rules={[{ required: true, message: '请选择角色' }]}
          extra={noRoles ? '这个账号没有可用角色，请先在机器人管理里给它授权角色。' : '只能选这个账号的可用角色。'}
        >
          <Select showSearch optionFilterProp="label" options={roleOptions} placeholder={account ? '选择角色' : '先选择账号'} loading={roles.loading} disabled={!account} />
        </Form.Item>
      </Form>
    </EditorModal>
  );
}
