import { SaveOutlined } from '@ant-design/icons';
import { Alert, App, Button, Flex, Select, Typography } from 'antd';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { accountDefaultRole, accountRoles, useConfigItems } from '../configData';
import { useMutation, useRequest } from '../hooks';
import type { SessionRole } from '../types';
import { ActionErrorAlert } from './ConfigActions';

const { Text, Paragraph } = Typography;

/** Option value for "no override": the account's default role applies. Cannot collide with a role code. */
export const INHERIT = '__inherit__';

/** `名称（代码）`, or the code alone when the name is missing or the same. */
function roleName(code: string, names: Map<string, string>): string {
  const name = names.get(code);
  return name && name !== code ? `${name}（${code}）` : code;
}

/** Picks the role of one session: inherit the Bot default (no override) or one of the Bot's available roles. */
export function SessionRoleEditor({ sessionId, onSaved }: { sessionId: string; onSaved: () => void }) {
  const { message } = App.useApp();
  const state = useRequest((signal) => api.sessionRole(sessionId, { signal }), [sessionId]);
  const accounts = useConfigItems(api.accounts);
  const roles = useConfigItems(api.roles);
  const current: SessionRole | undefined = state.data;
  const account = useMemo(
    () => accounts.items.find((item) => item.code === current?.accountId),
    [accounts.items, current?.accountId],
  );
  const names = useMemo(() => new Map(roles.items.map((role) => [role.code, role.name])), [roles.items]);
  const granted = useMemo(() => (account ? accountRoles(account) : []), [account]);
  const defaultRole = account ? accountDefaultRole(account) : null;
  const override = current?.roleCode ?? null;
  const [value, setValue] = useState<string>(INHERIT);
  useEffect(() => {
    setValue(override ?? INHERIT);
  }, [override]);

  const save = useMutation(async (code: string | null): Promise<SessionRole> => api.setSessionRole(sessionId, code));

  const options = useMemo(() => {
    // A stored override that is no longer among the Bot's roles stays selectable so it can be seen and replaced.
    const flagged = (code: string): string => `${roleName(code, names)}${granted.includes(code) ? '' : '（不在 Bot 可用角色里）'}`;
    return [
      { value: INHERIT, label: `继承 Bot 默认角色（${defaultRole ? roleName(defaultRole, names) : 'Bot 未设置默认角色'}）` },
      ...(override ? [{ value: override, label: flagged(override) }] : []),
      ...granted.filter((code) => code !== INHERIT && code !== override).map((code) => ({ value: code, label: flagged(code) })),
    ];
  }, [override, granted, defaultRole, names]);

  const loaded = Boolean(current);
  const unavailable = Boolean(state.error) || Boolean(accounts.error);
  // The Bot's settings could not be found although the account list answered: nothing can be assigned.
  const missing = loaded && !accounts.loading && !accounts.error && !account;
  const dirty = loaded && (value === INHERIT ? null : value) !== override;
  const effective = current?.effectiveRoleCode ?? null;
  const currentText = !loaded
    ? null
    : override
      ? `当前单独指定：${roleName(override, names)}${effective ? '' : '（已不可用：不在 Bot 的可用角色里）'}`
      : `当前继承 Bot 默认角色：${effective ? roleName(effective, names) : '没有可用角色（Bot 未设置默认角色，或默认角色已不可用）'}`;

  const submit = async (): Promise<void> => {
    const next = value === INHERIT ? null : value;
    const result = await save.run(next);
    if (!result.ok) return;
    message.success(next ? '会话角色已更新，即时生效' : '已改为继承 Bot 默认角色，即时生效');
    state.reload();
    onSaved();
  };

  return (
    <div style={{ marginTop: 16 }}>
      <Text strong>会话角色</Text>
      <Paragraph type="secondary" style={{ marginTop: 4, marginBottom: 8 }}>
        单独指定的角色优先于 Bot 配置；选「继承」会删除单独指定，回到 Bot 的默认角色。保存后即时生效。
      </Paragraph>
      {state.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="会话角色加载失败"
          description={`${state.error.message} 暂时无法修改会话角色。`}
          action={
            <Button size="small" onClick={state.reload}>
              重试
            </Button>
          }
        />
      )}
      {accounts.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="账号配置加载失败"
          description={`${accounts.error.message} 暂时无法修改会话角色。`}
          action={
            <Button size="small" onClick={accounts.reload}>
              重试
            </Button>
          }
        />
      )}
      {missing && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="未找到这个会话对应的 Bot 账号"
          description={accounts.truncated ? '账号列表只加载了前 100 项，这个会话的 Bot 可能不在其中。' : undefined}
        />
      )}
      <Flex gap="small" align="center" wrap>
        <Select
          aria-label="会话角色"
          value={value}
          onChange={setValue}
          options={options}
          loading={!loaded || accounts.loading || roles.loading}
          disabled={unavailable || missing}
          style={{ flex: 1, minWidth: 240 }}
        />
        <Button type="primary" icon={<SaveOutlined />} disabled={!dirty || unavailable || missing} loading={save.running} onClick={() => void submit()}>
          保存
        </Button>
      </Flex>
      {currentText && (
        <Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          {currentText}
        </Text>
      )}
      {roles.error && (
        <Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          角色名称未能加载（{roles.error.message}），暂以代码显示。
        </Text>
      )}
      <div style={{ marginTop: 8 }}>
        <ActionErrorAlert error={save.error} onClose={save.reset} title="会话角色保存失败" />
      </div>
    </div>
  );
}
