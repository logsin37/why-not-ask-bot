import { PlusOutlined } from '@ant-design/icons';
import { Alert, App, Button, Card, Descriptions, Empty, Flex, Space, Table, Tag, Tooltip, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { AccountEditor, outcomeOf, type AccountSaveOutcome, type AccountSection } from '../components/AccountEditor';
import { ActionErrorAlert, ConfirmRowAction, RowAction } from '../components/ConfigActions';
import { BridgeControl } from '../components/BridgeControl';
import { DetailDrawer, detailPlaceholder } from '../components/DetailDrawer';
import { ConfigObject, ConfigSection, DESCRIPTION_STYLES, type FieldRenderer } from '../components/ConfigView';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { MarkdownPreviewButton } from '../components/Markdown';
import { ConfiguredTag, ConnectionTag, EnabledTag } from '../components/Tags';
import { accountDefaultReviewer, accountDefaultRole, accountRoles, promptScene, useConfigItems, type ConfigItems } from '../configData';
import { isLongText, isPlainObject, isScalar, formatDateTime } from '../format';
import { pageCount, useDrawerSelection, useMutation, useRequest } from '../hooks';
import { channelLabel, titledCode } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type {
  AccountConfig,
  AccountSaved,
  AccountUpdateInput,
  BotDetail,
  BotRow,
  IntentReviewerConfig,
  Page,
  PromptConfig,
  RoleConfig,
} from '../types';

const { Text } = Typography;

/** The scene of the prompts a Bot's reply style is chosen from. */
const REPLY_STYLE_SCENE = 'reply_style';

const SUMMARY_KEYS = ['id', 'channel', 'bot_id', 'enabled', 'connection', 'has_secret'];

/** camelCase account fields that repeat a snake_case summary field of the bots API. */
const TWINS: Record<string, string> = { botId: 'bot_id', hasSecret: 'has_secret' };

/** Account fields shown elsewhere: `code` repeats the ID; the roles and the review settings sit in the cards above. */
const SKIPPED_KEYS = new Set(['code', 'roles', 'defaultRole', 'defaultReviewerCode', 'replyStylePromptCode']);

/** A reviewer or prompt the account refers to; red when it is not in the loaded list (`known` null: no verdict). */
function RefTag({ code, label, known }: { code: string; label: string; known: Set<string> | null }) {
  return (
    <Tag color={known && !known.has(code) ? 'red' : 'blue'}>
      {label}
      {known && !known.has(code) ? '（不存在）' : ''}
    </Tag>
  );
}

/** The detail carries the bot row (snake_case) and the account row (camelCase); both spellings render the same way. */
const RENDERERS: Record<string, FieldRenderer> = {
  channel: (value) => <>{channelLabel(typeof value === 'string' ? value : null)}</>,
  enabled: (value) => <EnabledTag enabled={value === true} />,
  connection: (value) => <ConnectionTag connection={String(value ?? '')} />,
  has_secret: (value) => <ConfiguredTag ok={value === true} />,
  hasSecret: (value) => <ConfiguredTag ok={value === true} />,
  createdAt: (value) => <>{formatDateTime(typeof value === 'number' ? value : null)}</>,
  updatedAt: (value) => <>{formatDateTime(typeof value === 'number' ? value : null)}</>,
  wecomIdentity: (value) =>
    isPlainObject(value) ? (
      <Descriptions
        bordered
        size="small"
        column={1}
        styles={DESCRIPTION_STYLES}
        items={[
          { key: 'cli', label: 'wecom-cli 命令', children: String(value.cli ?? 'wecom-cli') },
          { key: 'dir', label: '授权目录', children: <Text style={{ wordBreak: 'break-all' }}>{String(value.configDir ?? '')}</Text> },
        ]}
      />
    ) : (
      <Text type="secondary">未配置：不做企微人员登记</Text>
    ),
};

function ConnectionLegend() {
  return (
    <Space wrap size={[8, 4]} style={{ marginBottom: 16 }}>
      <Text type="secondary">连接状态：</Text>
      <ConnectionTag connection="connected" />
      <ConnectionTag connection="disconnected" />
      <ConnectionTag connection="stopped" />
      <ConnectionTag connection="disabled" />
    </Space>
  );
}

/** `名称（代码）`, or the code alone when the name is missing or the same. */
function roleName(code: string, roles: RoleConfig[]): string {
  const role = roles.find((item) => item.code === code);
  return role?.name && role.name !== code ? `${role.name}（${code}）` : code;
}

/** `known` is null while the role list is unavailable: codes are then shown without a verdict. */
function RoleTags({ codes, roles, known }: { codes: string[]; roles: RoleConfig[]; known: Set<string> | null }) {
  return (
    <Space wrap size={[4, 4]}>
      {codes.map((code) => (
        <Tag key={code} color={known && !known.has(code) ? 'red' : 'blue'}>
          {roleName(code, roles)}
          {known && !known.has(code) ? '（不存在）' : ''}
        </Tag>
      ))}
    </Space>
  );
}

/** The account's default role and the roles it may hand out, plus the way into the editor. */
function AccountRolesCard({
  account,
  roles,
  rolesUnavailable,
  editReason,
  onEdit,
}: {
  account: AccountConfig | undefined;
  roles: RoleConfig[];
  rolesUnavailable: boolean;
  /** Why editing is unavailable right now; null when it is available. */
  editReason: string | null;
  onEdit: () => void;
}) {
  const editButton = (
    <Button size="small" disabled={Boolean(editReason)} onClick={onEdit}>
      编辑
    </Button>
  );
  // null while the role list is unavailable: codes are then shown without a verdict.
  const known = rolesUnavailable ? null : new Set(roles.map((role) => role.code));
  const granted = account ? accountRoles(account) : [];
  const defaultRole = account ? accountDefaultRole(account) : null;
  return (
    <Card
      size="small"
      title="角色授权"
      extra={
        editReason ? (
          <Tooltip title={editReason}>
            <span style={{ display: 'inline-flex' }}>{editButton}</span>
          </Tooltip>
        ) : (
          editButton
        )
      }
      styles={{ body: { paddingTop: 12 } }}
    >
      {!account ? (
        <Text type="secondary">账号配置未加载，暂时无法显示或修改角色授权。</Text>
      ) : (
        <Descriptions
          bordered
          size="small"
          column={{ xs: 1, md: 2 }}
          styles={DESCRIPTION_STYLES}
          items={[
            {
              key: 'default',
              label: '默认角色',
              children: defaultRole ? <RoleTags codes={[defaultRole]} roles={roles} known={known} /> : <Text type="secondary">未设置：仅处理显式分配角色的会话</Text>,
            },
            {
              key: 'roles',
              label: '可用角色',
              children: granted.length > 0 ? <RoleTags codes={granted} roles={roles} known={known} /> : <Text type="secondary">无</Text>,
            },
          ]}
        />
      )}
      <Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
        会话角色只能从可用角色里选择；没有单独指定角色的会话使用默认角色。角色的分配即时生效。
      </Text>
    </Card>
  );
}

/** The account's default reviewer and reply style prompt, plus the way into the editor. */
function AccountReviewCard({
  account,
  reviewers,
  prompts,
  editReason,
  onEdit,
}: {
  account: AccountConfig | undefined;
  reviewers: ConfigItems<IntentReviewerConfig>;
  prompts: ConfigItems<PromptConfig>;
  /** Why editing is unavailable right now; null when it is available. */
  editReason: string | null;
  onEdit: () => void;
}) {
  const editButton = (
    <Button size="small" disabled={Boolean(editReason)} onClick={onEdit}>
      编辑
    </Button>
  );
  // null while a list is loading or unavailable: codes are then shown without a verdict.
  const reviewersKnown = reviewers.loading || reviewers.error ? null : new Set(reviewers.items.map((item) => item.code));
  const stylePrompts = prompts.items.filter((prompt) => promptScene(prompt) === REPLY_STYLE_SCENE);
  const stylesKnown = prompts.loading || prompts.error ? null : new Set(stylePrompts.map((prompt) => prompt.code));
  const defaultReviewer = account ? accountDefaultReviewer(account) : null;
  const reviewer = defaultReviewer ? reviewers.items.find((item) => item.code === defaultReviewer) : undefined;
  const stylePrompt = account ? account.replyStylePromptCode ?? null : null;
  const prompt = stylePrompt ? stylePrompts.find((item) => item.code === stylePrompt) : undefined;
  return (
    <Card
      size="small"
      title="审核与回复"
      extra={
        editReason ? (
          <Tooltip title={editReason}>
            <span style={{ display: 'inline-flex' }}>{editButton}</span>
          </Tooltip>
        ) : (
          editButton
        )
      }
      styles={{ body: { paddingTop: 12 } }}
    >
      {!account ? (
        <Text type="secondary">账号配置未加载，暂时无法显示或修改审核与回复设置。</Text>
      ) : (
        <Descriptions
          bordered
          size="small"
          column={{ xs: 1, md: 2 }}
          styles={DESCRIPTION_STYLES}
          items={[
            {
              key: 'reviewer',
              label: '默认审核器',
              children: defaultReviewer ? (
                <Space size={4} wrap>
                  <RefTag code={defaultReviewer} label={titledCode(defaultReviewer, reviewer?.name)} known={reviewersKnown} />
                  {reviewer?.ready === false ? (
                    <Tooltip title="所选模型还没有填写 API Key，审核不会放行">
                      <Tag color="warning">未就绪</Tag>
                    </Tooltip>
                  ) : null}
                </Space>
              ) : (
                <Text type="secondary">未设置：没有单独指定审核器的会话没有可用审核器</Text>
              ),
            },
            {
              key: 'style',
              label: '回复风格提示词',
              children: stylePrompt ? (
                <Space size={4} wrap>
                  <RefTag code={stylePrompt} label={titledCode(stylePrompt, prompt?.name)} known={stylesKnown} />
                  <MarkdownPreviewButton
                    label="预览回复风格提示词"
                    title={`回复风格提示词 · ${stylePrompt}`}
                    load={async (signal) => ({ markdown: (await api.prompt(stylePrompt, { signal })).content })}
                    emptyText="提示词内容为空"
                  />
                </Space>
              ) : (
                <Text type="secondary">未设置：不附加回复风格</Text>
              ),
            },
          ]}
        />
      )}
      <Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
        会话没有单独指定审核器时使用默认审核器。两项保存后即时生效。
      </Text>
    </Card>
  );
}

function BotDetailBody({ detail }: { detail: BotDetail }) {
  const scalars: Record<string, unknown> = {};
  const others: Array<[string, unknown]> = [];
  for (const key of SUMMARY_KEYS) {
    if (key in detail) scalars[key] = detail[key];
  }
  for (const [key, value] of Object.entries(detail)) {
    if (key in scalars || key === 'access' || SKIPPED_KEYS.has(key)) continue;
    if (TWINS[key] && TWINS[key] in detail) continue;
    if (isScalar(value) && !isLongText(value)) scalars[key] = value;
    else others.push([key, value]);
  }
  return (
    <Flex vertical gap="middle">
      <ConfigObject value={scalars} renderers={RENDERERS} />
      {/* Only older backends add an `access` block; roles are shown in the card above otherwise. */}
      {'access' in detail &&
        (isPlainObject(detail.access) ? (
          <ConfigSection fieldKey="access" value={detail.access} />
        ) : (
          <Text type="secondary">未配置权限。</Text>
        ))}
      {others.map(([key, value]) =>
        key === 'wecomIdentity' ? (
          // 企微身份 CLI 的两个字段在通用视图里会被套上 OpenCode 的标签，这里按它自己的含义展示。
          <div key={key}>
            <Text strong>企微身份 CLI</Text>
            <div style={{ marginTop: 8 }}>{RENDERERS.wecomIdentity(value, key)}</div>
          </div>
        ) : (
          <ConfigSection key={key} fieldKey={key} value={value} />
        ),
      )}
    </Flex>
  );
}

function BotDetail({
  bot,
  account,
  accountsNotice,
  roles,
  rolesUnavailable,
  rolesError,
  onEditRoles,
  reviewers,
  prompts,
  onEditReview,
}: {
  bot: BotRow;
  /** Account settings of this bot; undefined while the account list is loading, failed or lacks it. */
  account: AccountConfig | undefined;
  /** Why the account settings are missing, when they are. */
  accountsNotice: string;
  roles: RoleConfig[];
  rolesUnavailable: boolean;
  rolesError: Error | undefined;
  onEditRoles: (account: AccountConfig) => void;
  reviewers: ConfigItems<IntentReviewerConfig>;
  prompts: ConfigItems<PromptConfig>;
  onEditReview: (account: AccountConfig) => void;
}) {
  const state = useRequest((signal) => api.bot(bot.id, { signal }), [bot.id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这个机器人' });
  const editRolesReason = !account
    ? accountsNotice
    : rolesUnavailable
      ? `角色列表加载失败：${rolesError?.message ?? '原因未知'}`
      : null;
  // Either list missing leaves a choice incomplete, so the review section waits for it.
  const editReviewReason = !account
    ? accountsNotice
    : reviewers.error
      ? `审核器列表加载失败：${reviewers.error.message}`
      : prompts.error
        ? `提示词列表加载失败：${prompts.error.message}`
        : null;
  if (placeholder) return placeholder;
  return (
    <Flex vertical gap="middle">
      <AccountRolesCard
        account={account}
        roles={roles}
        rolesUnavailable={rolesUnavailable}
        editReason={editRolesReason}
        onEdit={() => account && onEditRoles(account)}
      />
      <AccountReviewCard
        account={account}
        reviewers={reviewers}
        prompts={prompts}
        editReason={editReviewReason}
        onEdit={() => account && onEditReview(account)}
      />
      <BotDetailBody detail={state.data!} />
    </Flex>
  );
}

export function BotsPage() {
  const { message } = App.useApp();
  const { page, pageSize, onPageChange, setParams } = usePaging();
  const bots = useRequest((signal) => api.bots({ page, page_size: pageSize }, { signal }), [page, pageSize]);
  // Account settings (name, roles, stored secret) come from the configuration API; connection state from the bot list.
  const accounts = useConfigItems(api.accounts);
  const roles = useConfigItems(api.roles);
  const reviewers = useConfigItems(api.intentReviewers);
  const prompts = useConfigItems(api.prompts);
  const drawer = useDrawerSelection<BotRow>();
  const [section, setSection] = useState<AccountSection>('all');
  const editor = useDrawerSelection<AccountConfig | null>();
  const update = useMutation(async (code: string, input: AccountUpdateInput): Promise<AccountSaved> => api.updateAccount(code, input));
  const remove = useMutation(async (code: string) => {
    await api.deleteAccount(code);
  });
  const [pending, setPending] = useState<{ id: string; action: 'toggle' | 'delete' }>();
  const [actionError, setActionError] = useState<Error>();
  const [restartNeeded, setRestartNeeded] = useState(false);

  useEffect(() => {
    const data: Page<BotRow> | undefined = bots.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [bots.data, page, pageSize, setParams]);

  const accountByCode = useMemo(() => new Map(accounts.items.map((item) => [item.code, item])), [accounts.items]);
  /** Why a bot's account settings are missing; only read when the list does not contain that bot. */
  const accountsNotice = accounts.error
    ? `账号配置加载失败：${accounts.error.message}`
    : accounts.loading
      ? '账号配置加载中…'
      : '这个 Bot 不在账号配置里';
  const refresh = (): void => {
    bots.reload();
    accounts.reload();
    roles.reload();
    reviewers.reload();
    prompts.reload();
  };

  /** After a saved account: both lists are re-read; the restart notice stays until the bridge is restarted or it is dismissed. */
  const afterSave = (outcome: AccountSaveOutcome): void => {
    if (outcome.connectionChanged) setRestartNeeded(true);
    bots.reload();
    accounts.reload();
  };

  const openEditor = (account: AccountConfig | null, next: AccountSection): void => {
    setSection(next);
    editor.open(account);
  };

  const handleToggle = async (account: AccountConfig): Promise<void> => {
    setPending({ id: account.code, action: 'toggle' });
    setActionError(undefined);
    const result = await update.run(account.code, { enabled: !account.enabled });
    setPending(undefined);
    if (result.ok) {
      const { connectionChanged, restartRequired } = outcomeOf(result.value);
      const effect = !connectionChanged ? '' : restartRequired ? '，重启桥接后生效' : '，启动桥接后生效';
      message.success(`机器人 ${account.code} 已${account.enabled ? '停用' : '启用'}${effect}`);
      afterSave({ connectionChanged, restartRequired });
    } else {
      setActionError(result.error);
    }
  };

  const handleDelete = async (account: AccountConfig): Promise<void> => {
    setPending({ id: account.code, action: 'delete' });
    setActionError(undefined);
    const result = await remove.run(account.code);
    setPending(undefined);
    if (result.ok) {
      message.success(`已删除机器人 ${account.code}`);
      bots.reload();
      accounts.reload();
    } else {
      setActionError(result.error);
    }
  };

  const columns: Columns<BotRow> = [
    {
      title: 'ID',
      dataIndex: 'id',
      render: (_: unknown, row: BotRow) => (
        <RecordLink onClick={() => drawer.open(row)} title={row.id}>
          {row.id}
        </RecordLink>
      ),
    },
    { title: '渠道', dataIndex: 'channel', render: (value: string) => channelLabel(value) },
    { title: 'BotID', dataIndex: 'bot_id', ellipsis: true, render: (value: string) => value || '—' },
    { title: '启用', dataIndex: 'enabled', render: (value: boolean) => <EnabledTag enabled={value === true} /> },
    { title: '连接状态', dataIndex: 'connection', render: (value: string) => <ConnectionTag connection={value} /> },
    { title: 'Bot Secret', dataIndex: 'has_secret', render: (value: boolean) => <ConfiguredTag ok={value === true} /> },
    {
      title: '角色授权',
      key: 'roles',
      render: (_: unknown, row: BotRow) => {
        const account = accountByCode.get(row.id);
        if (!account) return <Text type="secondary">{accounts.loading ? '加载中…' : '未加载'}</Text>;
        const defaultRole = accountDefaultRole(account);
        const granted = accountRoles(account);
        return (
          <Space wrap size={[4, 4]}>
            <Text type="secondary">默认</Text>
            {defaultRole ? <Tag color="blue">{roleName(defaultRole, roles.items)}</Tag> : <Text type="secondary">未设置</Text>}
            <Text type="secondary">· 可用 {granted.length} 个角色</Text>
          </Space>
        );
      },
    },
    {
      title: '操作',
      key: 'actions',
      fixed: 'right',
      render: (_: unknown, row: BotRow) => {
        const account = accountByCode.get(row.id);
        const blocker = account ? null : accountsNotice;
        const enabled = account?.enabled ?? row.enabled;
        const hasHistory = account?.hasHistory === true;
        return (
          <Space size={0}>
            <RowAction label="编辑" disabled={Boolean(blocker)} disabledReason={blocker ?? undefined} onClick={() => account && openEditor(account, 'all')} />
            <ConfirmRowAction
              label={enabled ? '停用' : '启用'}
              title={enabled ? '停用这个机器人？' : '启用这个机器人？'}
              description="启用或停用在桥接下次启动或重启后生效。"
              disabled={Boolean(blocker)}
              disabledReason={blocker ?? undefined}
              loading={pending?.id === row.id && pending.action === 'toggle'}
              onConfirm={() => account && void handleToggle(account)}
            />
            <ConfirmRowAction
              label="删除"
              danger
              title="删除这个机器人？"
              description={`${row.id} 的账号配置删除后不可恢复。运行中的桥接还连着它时不能删除：请先停用，再重启桥接。`}
              disabled={Boolean(blocker) || hasHistory}
              disabledReason={
                blocker ?? (hasHistory ? '已有任务或会话历史的账号不能删除，请改为停用' : undefined)
              }
              loading={pending?.id === row.id && pending.action === 'delete'}
              onConfirm={() => account && void handleDelete(account)}
            />
          </Space>
        );
      },
    },
  ];

  const current = drawer.current;
  const editing = editor.current;
  const currentAccount = current ? accountByCode.get(current.id) : undefined;
  return (
    <>
      <PageHeader
        title="机器人管理"
        description="企微机器人账号及其连接状态。在这里新建、修改、启停和删除账号，分配可用角色与默认角色，设置默认审核器与回复风格提示词；连接信息的改动需重启桥接生效，其余即时生效。"
        extra={
          <>
            <Button type="primary" icon={<PlusOutlined />} disabled={Boolean(accounts.error)} onClick={() => openEditor(null, 'all')}>
              新建机器人
            </Button>
            <RefreshButton loading={bots.loading || accounts.loading} onClick={refresh} />
          </>
        }
      />
      <ConnectionLegend />
      <BridgeControl
        pendingChanges={restartNeeded}
        onApplied={() => {
          setRestartNeeded(false);
          refresh();
        }}
        onDismiss={() => setRestartNeeded(false)}
      />
      {accounts.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="账号配置加载失败"
          description={`${accounts.error.message} 目前只能查看机器人，无法新建、修改或启停。`}
          action={
            <Button size="small" onClick={accounts.reload}>
              重试
            </Button>
          }
        />
      )}
      {accounts.truncated || roles.truncated || reviewers.truncated || prompts.truncated ? (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="账号、角色、审核器或提示词列表只加载了前 100 项，后面的条目暂时无法编辑。" />
      ) : null}
      {bots.error && <LoadError error={bots.error} onRetry={refresh} />}
      <ActionErrorAlert error={actionError} onClose={() => setActionError(undefined)} />
      <Table<BotRow>
        rowKey="id"
        columns={columns}
        dataSource={bots.data?.items ?? []}
        loading={bots.loading}
        pagination={tablePagination(bots.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={bots.error ? '数据未加载，请先重试' : '还没有配置机器人'} /> }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `机器人 ${current.id}` : '机器人'}
        extra={current ? <ConnectionTag connection={current.connection} /> : undefined}
        notice="下方详情为只读；角色授权、默认审核器和回复风格在上面的卡片里点「编辑」修改，保存后即时生效。"
      >
        {current && (
          <BotDetail
            key={current.id}
            bot={current}
            account={currentAccount}
            accountsNotice={accountsNotice}
            roles={roles.items}
            rolesUnavailable={Boolean(roles.error)}
            rolesError={roles.error}
            onEditRoles={(account) => openEditor(account, 'roles')}
            reviewers={reviewers}
            prompts={prompts}
            onEditReview={(account) => openEditor(account, 'review')}
          />
        )}
      </DetailDrawer>
      {editing !== undefined && (
        <AccountEditor
          key={`${editing?.code ?? 'new'}:${section}`}
          open={editor.isOpen}
          editing={editing}
          section={section}
          roles={roles.items}
          reviewers={reviewers.items}
          prompts={prompts.items}
          onClose={editor.close}
          onSaved={afterSave}
        />
      )}
    </>
  );
}
