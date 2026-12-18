import { Empty, Flex, Space, Table, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect } from 'react';
import { api } from '../api';
import { DetailDrawer, detailPlaceholder } from '../components/DetailDrawer';
import { ConfigObject, ConfigSection, type FieldRenderer } from '../components/ConfigView';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { MarkdownPreviewButton, SourcePath } from '../components/Markdown';
import { ConfiguredTag, ConnectionTag, EnabledTag } from '../components/Tags';
import { isLongText, isPlainObject, isScalar } from '../format';
import { pageCount, useDrawerSelection, useRequest } from '../hooks';
import { channelLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { BotDetail, BotRow, Page } from '../types';

const { Text } = Typography;

const SUMMARY_KEYS = ['id', 'channel', 'bot_id', 'enabled', 'connection', 'has_secret', 'default_reply_style_markdown_path'];
// Account fields of the pre-RBAC permission format; with `access` present they are inert model defaults.
const LEGACY_KEYS = ['default_access', 'default_permissions', 'members', 'roles', 'direct_chats', 'groups', 'targets', 'skills'];

const RENDERERS = (botId: string): Record<string, FieldRenderer> => ({
  channel: (value) => <>{channelLabel(typeof value === 'string' ? value : null)}</>,
  enabled: (value) => <EnabledTag enabled={value === true} />,
  connection: (value) => <ConnectionTag connection={String(value ?? '')} />,
  has_secret: (value) => <ConfiguredTag ok={value === true} />,
  default_reply_style_markdown_path: (value) =>
    typeof value === 'string' && value ? (
      <Space size={4} wrap>
        <Text className="mono" copyable={{ text: value }} style={{ wordBreak: 'break-all' }}>
          {value}
        </Text>
        <MarkdownPreviewButton
          label="预览回复风格"
          title={`预览回复风格 · ${botId}`}
          load={(signal) => api.replyStyle(botId, { signal })}
          renderMeta={(document) => <SourcePath path={document.path} />}
          emptyText="回复风格文件为空"
        />
      </Space>
    ) : (
      <Space size={4} wrap>
        <Text type="secondary">未配置</Text>
        <MarkdownPreviewButton
          label="预览回复风格"
          load={(signal) => api.replyStyle(botId, { signal })}
          disabledReason="未配置回复风格文件"
        />
      </Space>
    ),
});

const COLUMNS = (open: (row: BotRow) => void): Columns<BotRow> => [
  {
    title: 'ID',
    dataIndex: 'id',
    render: (_: unknown, row: BotRow) => (
      <RecordLink onClick={() => open(row)} title={row.id}>
        {row.id}
      </RecordLink>
    ),
  },
  { title: '渠道', dataIndex: 'channel', render: (value: string) => channelLabel(value) },
  { title: 'BotID', dataIndex: 'bot_id', ellipsis: true, render: (value: string) => value || '—' },
  { title: '启用', dataIndex: 'enabled', render: (value: boolean) => <EnabledTag enabled={value === true} /> },
  { title: '连接状态', dataIndex: 'connection', render: (value: string) => <ConnectionTag connection={value} /> },
  { title: 'Bot Secret', dataIndex: 'has_secret', render: (value: boolean) => <ConfiguredTag ok={value === true} /> },
];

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

function BotDetailBody({ detail }: { detail: BotDetail }) {
  const access = detail.access;
  const usesAccess = isPlainObject(access);
  const scalars: Record<string, unknown> = {};
  const legacy: Record<string, unknown> = {};
  const others: Array<[string, unknown]> = [];
  for (const key of SUMMARY_KEYS) {
    if (key in detail) scalars[key] = detail[key];
  }
  for (const [key, value] of Object.entries(detail)) {
    if (key in scalars || key === 'access') continue;
    if (LEGACY_KEYS.includes(key)) {
      if (!usesAccess) legacy[key] = value;
      continue;
    }
    if (isScalar(value) && !isLongText(value)) scalars[key] = value;
    else others.push([key, value]);
  }
  return (
    <Flex vertical gap="middle">
      <ConfigObject value={scalars} renderers={RENDERERS(detail.id)} />
      {usesAccess ? (
        <ConfigSection fieldKey="access" value={access} />
      ) : Object.keys(legacy).length > 0 ? (
        <ConfigSection fieldKey="legacy" value={legacy} />
      ) : (
        <Text type="secondary">未配置权限。</Text>
      )}
      {others.map(([key, value]) => (
        <ConfigSection key={key} fieldKey={key} value={value} />
      ))}
    </Flex>
  );
}

function BotDetail({ bot }: { bot: BotRow }) {
  const state = useRequest((signal) => api.bot(bot.id, { signal }), [bot.id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这个机器人' });
  if (placeholder) return placeholder;
  return <BotDetailBody detail={state.data!} />;
}

export function BotsPage() {
  const { page, pageSize, onPageChange, setParams } = usePaging();
  const state = useRequest((signal) => api.bots({ page, page_size: pageSize }, { signal }), [page, pageSize]);
  const drawer = useDrawerSelection<BotRow>();

  useEffect(() => {
    const data: Page<BotRow> | undefined = state.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  const current = drawer.current;
  return (
    <>
      <PageHeader
        title="机器人管理"
        description="已配置的 Bot 账号及其连接状态，点击 ID 查看只读详情。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      <ConnectionLegend />
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<BotRow>
        rowKey="id"
        columns={COLUMNS(drawer.open)}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '还没有配置机器人'} /> }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `机器人 ${current.id}` : '机器人'}
        extra={current ? <ConnectionTag connection={current.connection} /> : undefined}
      >
        {current && <BotDetail key={current.id} bot={current} />}
      </DetailDrawer>
    </>
  );
}
