import { SaveOutlined } from '@ant-design/icons';
import { Alert, App, Button, Flex, Select, Typography } from 'antd';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { accountDefaultReviewer, useConfigItems } from '../configData';
import { useMutation, useRequest } from '../hooks';
import { titledCode } from '../labels';
import { navigate } from '../router';
import type { SessionReviewer } from '../types';
import { ActionErrorAlert } from './ConfigActions';
import { INHERIT } from './SessionRoleEditor';

const { Text, Paragraph } = Typography;

/**
 * Picks the reviewer of one session: inherit the Bot default (no override) or one of the configured
 * intent reviewers. The same choice, and the same way back, as the session role below.
 */
export function SessionReviewerEditor({
  sessionId,
  accountId,
  onSaved,
}: {
  sessionId: string;
  /** The Bot of the session; only read to name its default reviewer in the "inherit" option. */
  accountId: string;
  onSaved: () => void;
}) {
  const { message } = App.useApp();
  const state = useRequest((signal) => api.sessionReviewer(sessionId, { signal }), [sessionId]);
  const accounts = useConfigItems(api.accounts);
  const reviewers = useConfigItems(api.intentReviewers);
  const current: SessionReviewer | undefined = state.data;
  const account = useMemo(() => accounts.items.find((item) => item.code === accountId), [accounts.items, accountId]);
  const names = useMemo(() => new Map(reviewers.items.map((item) => [item.code, item.name])), [reviewers.items]);
  const defaultReviewer = account ? accountDefaultReviewer(account) : null;
  const override = current?.reviewerCode ?? null;
  const [value, setValue] = useState<string>(INHERIT);
  useEffect(() => {
    setValue(override ?? INHERIT);
  }, [override]);

  const save = useMutation(async (code: string | null): Promise<SessionReviewer> => api.setSessionReviewer(sessionId, code));

  const options = useMemo(() => {
    const listed = reviewers.items.map((item) => item.code).filter((code) => code !== INHERIT);
    // No verdict while the list is unavailable; a stored override whose reviewer is gone stays selectable so it can be replaced.
    const known = reviewers.loading || reviewers.error ? null : new Set(listed);
    const flagged = (code: string): string => `${titledCode(code, names.get(code))}${known && !known.has(code) ? '（不在审核器列表里）' : ''}`;
    const defaultText = defaultReviewer ? titledCode(defaultReviewer, names.get(defaultReviewer)) : account ? 'Bot 未设置默认审核器' : 'Bot 账号未加载';
    return [
      { value: INHERIT, label: `继承 Bot 默认审核器（${defaultText}）` },
      ...(override ? [{ value: override, label: flagged(override) }] : []),
      ...listed.filter((code) => code !== override).map((code) => ({ value: code, label: flagged(code) })),
    ];
  }, [override, reviewers.items, reviewers.loading, reviewers.error, defaultReviewer, names, account]);

  const loaded = Boolean(current);
  // Without the reviewer list nothing can be chosen; without the account list the Bot default that "inherit" falls back to is unknown.
  const unavailable = Boolean(state.error) || Boolean(accounts.error) || Boolean(reviewers.error);
  const dirty = loaded && (value === INHERIT ? null : value) !== override;
  const effective = current?.effectiveReviewerCode ?? null;
  const currentText = !loaded
    ? null
    : override
      ? `当前单独指定：${titledCode(override, names.get(override))}${effective ? '' : '（已不可用：不在审核器列表里）'}`
      : `当前继承 Bot 默认审核器：${
          effective ? titledCode(effective, names.get(effective)) : '没有可用审核器（Bot 未设置默认审核器，或默认审核器已不可用）'
        }`;
  const noReviewers = loaded && !reviewers.loading && !reviewers.error && reviewers.items.length === 0;

  const submit = async (): Promise<void> => {
    const next = value === INHERIT ? null : value;
    const result = await save.run(next);
    if (!result.ok) return;
    message.success(next ? '会话审核器已更新，即时生效' : '已改为继承 Bot 默认审核器，即时生效');
    state.reload();
    onSaved();
  };

  return (
    <div style={{ marginTop: 16 }}>
      <Text strong>会话审核器</Text>
      <Paragraph type="secondary" style={{ marginTop: 4, marginBottom: 8 }}>
        单独指定的审核器优先于 Bot 配置；选「继承」会删除单独指定，回到 Bot 的默认审核器。保存后即时生效。
      </Paragraph>
      {state.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="会话审核器加载失败"
          description={`${state.error.message} 暂时无法修改会话审核器。`}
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
          description={`${accounts.error.message} 暂时无法修改会话审核器。`}
          action={
            <Button size="small" onClick={accounts.reload}>
              重试
            </Button>
          }
        />
      )}
      {reviewers.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="审核器列表加载失败"
          description={`${reviewers.error.message} 暂时无法选择审核器。`}
          action={
            <Button size="small" onClick={reviewers.reload}>
              重试
            </Button>
          }
        />
      )}
      <Flex gap="small" align="center" wrap>
        <Select
          aria-label="会话审核器"
          value={value}
          onChange={setValue}
          options={options}
          loading={!loaded || reviewers.loading}
          disabled={unavailable}
          style={{ flex: 1, minWidth: 240 }}
        />
        <Button type="primary" icon={<SaveOutlined />} disabled={!dirty || unavailable} loading={save.running} onClick={() => void submit()}>
          保存
        </Button>
      </Flex>
      {currentText && (
        <Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          {currentText}
        </Text>
      )}
      {noReviewers && (
        <Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          还没有配置意图审核器。
          <Button type="link" size="small" style={{ padding: 0 }} onClick={() => navigate('/intent-review')}>
            去配置审核器
          </Button>
        </Text>
      )}
      {reviewers.truncated && (
        <Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          审核器列表只加载了前 100 项，后面的暂时无法选择。
        </Text>
      )}
      <div style={{ marginTop: 8 }}>
        <ActionErrorAlert error={save.error} onClose={save.reset} title="会话审核器保存失败" />
      </div>
    </div>
  );
}
