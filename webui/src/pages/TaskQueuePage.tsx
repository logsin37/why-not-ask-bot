import { Alert, Button, Descriptions, Empty, Flex, Select, Space, Table, Tag, Typography } from 'antd';
import type { SelectProps } from 'antd';
import { useEffect, type CSSProperties } from 'react';
import { api, ApiError } from '../api';
import { DESCRIPTION_STYLES } from '../components/ConfigView';
import { DetailDrawer, detailPlaceholder } from '../components/DetailDrawer';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { ChatTypeTag, QueueStateTag } from '../components/Tags';
import { formatDateTime } from '../format';
import { pageCount, readFilter, useDrawerSelection, useRequest } from '../hooks';
import {
  CHAT_TYPE_LABELS,
  QUEUE_BLOCKER_KIND_LABELS,
  QUEUE_REASONS,
  QUEUE_STATE_OPTIONS,
  channelLabel,
} from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { Columns, Page, QueueBlocker, QueueBlockerKind, QueueDiagnosis, TaskQueueRow } from '../types';
import { useRecordFilters } from '../useFilterOptions';

const { Text } = Typography;

/** 抽屉开着时按这个间隔重取排队原因；页面不可见时暂停。 */
const REFRESH_MS = 5000;
const CHAT_TYPE_OPTIONS = Object.entries(CHAT_TYPE_LABELS).map(([value, label]) => ({ value, label }));
const resetFilters = { state: undefined, channel: undefined, account_id: undefined, chat_type: undefined, page: undefined };
/** 状态标签外的按钮只负责可点击和可键盘聚焦，外观与普通标签一致。 */
const STATUS_BUTTON_STYLE: CSSProperties = {
  display: 'inline-flex',
  padding: 0,
  border: 0,
  borderRadius: 6,
  background: 'transparent',
  cursor: 'pointer',
  lineHeight: 0,
};

/** 队列中的状态是入口：点开右侧抽屉看此刻的排队原因。 */
function StateCell({ row, open }: { row: TaskQueueRow; open: (row: TaskQueueRow) => void }) {
  const tag = <QueueStateTag state={row.state} />;
  if (row.state !== 'queued') return tag;
  return (
    <button type="button" style={STATUS_BUTTON_STYLE} title="查看排队原因"
      aria-label={`查看 ${row.id} 的排队原因`} aria-haspopup="dialog" onClick={() => open(row)}>
      {tag}
    </button>
  );
}

function copyable(value: string | null | undefined) {
  if (!value) return '—';
  return (
    <Text className="mono" copyable={{ text: value }} style={{ wordBreak: 'break-all' }}>
      {value}
    </Text>
  );
}

const COLUMNS = (open: (row: TaskQueueRow) => void): Columns<TaskQueueRow> => [
  { title: '任务 ID', dataIndex: 'id', render: (value: string) => copyable(value) },
  { title: '提交时间', dataIndex: 'received', render: (value: number | null) => formatDateTime(value) },
  { title: '状态', dataIndex: 'state', render: (_: unknown, row: TaskQueueRow) => <StateCell row={row} open={open} /> },
  {
    title: '会话标识',
    dataIndex: 'session_id',
    ellipsis: true,
    render: (value: string) => (value ? <span className="mono">{value}</span> : '—'),
  },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string) => value || '—' },
  { title: '会话类型', dataIndex: 'chat_type', render: (value: string) => <ChatTypeTag chatType={value} /> },
  { title: '会话名称', dataIndex: 'chat_name', ellipsis: true, render: (value: string | null) => value || '—' },
  { title: '会话 ID', dataIndex: 'chat_id', ellipsis: true, render: (value: string) => value || '—' },
];

function PathText({ value }: { value: string }) {
  return (
    <Text className="mono" style={{ wordBreak: 'break-all' }}>
      {value}
    </Text>
  );
}

/** 路径冲突的两端：本任务与阻塞任务各自的访问路径；相同时只列一次。 */
function ConflictPaths({ blocker }: { blocker: QueueBlocker }) {
  const mine = blocker.path;
  const theirs = blocker.blocking_path;
  if (blocker.kind !== 'path' || (!mine && !theirs)) return '—';
  if (!mine || mine === theirs) return <PathText value={theirs!} />;
  if (!theirs) return <PathText value={mine} />;
  return (
    <Flex vertical gap={4}>
      <Text type="secondary" style={{ fontSize: 12 }}>本任务路径</Text>
      <PathText value={mine} />
      <Text type="secondary" style={{ fontSize: 12 }}>阻塞任务路径</Text>
      <PathText value={theirs} />
    </Flex>
  );
}

const BLOCKER_COLUMNS: Columns<QueueBlocker> = [
  {
    title: '阻塞类型',
    dataIndex: 'kind',
    render: (kind: QueueBlockerKind) => QUEUE_BLOCKER_KIND_LABELS[kind] ?? kind,
  },
  { title: '阻塞任务 ID', dataIndex: 'task_id', render: (value: string | null) => copyable(value) },
  { title: '任务状态', dataIndex: 'state', render: (state: string) => <QueueStateTag state={state} /> },
  { title: '冲突路径', key: 'paths', render: (_: unknown, row: QueueBlocker) => <ConflictPaths blocker={row} /> },
];

function Diagnosis({ queue }: { queue: QueueDiagnosis }) {
  const primary = QUEUE_REASONS[queue.reason] ?? QUEUE_REASONS.unknown;
  const others = queue.reasons.filter((reason) => reason !== queue.reason);
  const runtime = queue.runtime;
  const slots = runtime.slots_used !== null && runtime.slots_total !== null
    ? `${runtime.slots_used} / ${runtime.slots_total}`
    : '—';
  return (
    <Flex vertical gap="middle">
      <Alert type={primary.alert} showIcon message={primary.title} description={primary.description} />
      {others.length > 0 && (
        <Space wrap size={[4, 4]}>
          <Text type="secondary">同时成立：</Text>
          {others.map((reason) => (
            <Tag key={reason}>{QUEUE_REASONS[reason]?.title ?? reason}</Tag>
          ))}
        </Space>
      )}
      <Text strong>阻塞任务</Text>
      {queue.blockers.length === 0 ? (
        <Text type="secondary">没有发现阻塞任务。</Text>
      ) : (
        <Table<QueueBlocker>
          size="small"
          rowKey={(row) => `${row.kind}:${row.task_id}`}
          pagination={false}
          columns={BLOCKER_COLUMNS}
          dataSource={queue.blockers}
          scroll={{ x: 'max-content' }}
        />
      )}
      <Text strong>运行状态</Text>
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={[
          {
            key: 'bridge',
            label: 'Bridge',
            children: runtime.bridge_running ? <Tag color="success">运行中</Tag> : <Tag color="warning">已停止</Tag>,
          },
          {
            key: 'bot',
            label: 'Bot',
            children: runtime.bot_enabled === null
              ? '—'
              : runtime.bot_enabled
                ? <Tag color="success">已启用</Tag>
                : <Tag color="warning">未启用</Tag>,
          },
          { key: 'slots', label: '执行槽占用', children: slots },
        ]}
      />
    </Flex>
  );
}

function QueueReasonBody({ taskId }: { taskId: string }) {
  const state = useRequest((signal) => api.taskQueueEntry(taskId, { signal }), [taskId]);
  const missing = state.error instanceof ApiError && state.error.status === 404;
  const { reload } = state;
  // 排队原因随阻塞任务变化：抽屉开着时定时重取；任务离开队列（404）后不再刷新。
  useEffect(() => {
    if (missing) return;
    const tick = () => {
      if (document.visibilityState === 'visible') reload();
    };
    const timer = window.setInterval(tick, REFRESH_MS);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [reload, missing]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '任务已离开队列' });
  if (placeholder) return placeholder;
  const detail = state.data!;
  return (
    <Flex vertical gap="middle">
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Diagnosis queue={detail.queue} />
      <Text strong>任务信息</Text>
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={[
          { key: 'id', label: '任务 ID', children: copyable(detail.id) },
          { key: 'state', label: '状态', children: <QueueStateTag state={detail.state} /> },
          { key: 'received', label: '提交时间', children: formatDateTime(detail.received) },
          { key: 'channel', label: '渠道', children: channelLabel(detail.channel) },
          { key: 'account', label: 'Bot', children: detail.account_id || '—' },
          { key: 'type', label: '会话类型', children: <ChatTypeTag chatType={detail.chat_type} /> },
          { key: 'name', label: '会话名称', children: detail.chat_name || '—' },
          { key: 'chat', label: '会话 ID', children: copyable(detail.chat_id) },
          { key: 'session', label: '会话标识', children: copyable(detail.session_id) },
        ]}
      />
    </Flex>
  );
}

export function TaskQueuePage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const chatType = readFilter(params, 'chat_type');
  const state = readFilter(params, 'state');
  const filters = useRecordFilters();
  const queue = useRequest(
    (signal) => api.taskQueue({ page, page_size: pageSize, state, channel, account_id: accountId, chat_type: chatType }, { signal }),
    [page, pageSize, state, channel, accountId, chatType],
  );
  const drawer = useDrawerSelection<TaskQueueRow>();

  useEffect(() => {
    const data: Page<TaskQueueRow> | undefined = queue.data;
    // 队列一直在变：任务派发或结束后离开列表，超出范围的页码退回最后一页。
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [queue.data, page, pageSize, setParams]);

  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  const selectStyle: SelectProps['style'] = { maxWidth: '100%' };
  const current = drawer.current;
  return (
    <>
      <PageHeader
        title="任务队列"
        description="已受理但尚未结束的任务：队列中和执行中。点击「队列中」查看此刻的排队原因。"
        extra={<RefreshButton loading={queue.loading} onClick={queue.reload} />}
      />
      <Flex wrap gap="small" align="center" style={{ marginBottom: 16 }}>
        <Select
          aria-label="状态"
          prefix="状态"
          allowClear
          placeholder="全部"
          style={{ ...selectStyle, width: 136 }}
          options={QUEUE_STATE_OPTIONS}
          value={state}
          onChange={(value: string | undefined) => setParams({ state: value, page: undefined })}
        />
        <Select
          aria-label="渠道"
          prefix="渠道"
          allowClear
          placeholder="全部"
          style={{ ...selectStyle, width: 150 }}
          loading={filters.loading}
          options={filters.channelOptions}
          value={channel}
          onChange={(value: string | undefined) => setParams({ channel: value, account_id: undefined, page: undefined })}
        />
        <Select
          aria-label="Bot"
          prefix="Bot"
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="全部"
          style={{ ...selectStyle, width: 250 }}
          loading={filters.loading}
          options={botOptions}
          value={accountId}
          onChange={(value: string | undefined) => setParams({ account_id: value, page: undefined })}
        />
        <Select
          aria-label="会话类型"
          prefix="类型"
          allowClear
          placeholder="全部"
          style={{ ...selectStyle, width: 140 }}
          options={CHAT_TYPE_OPTIONS}
          value={chatType}
          onChange={(value: string | undefined) => setParams({ chat_type: value, page: undefined })}
        />
        <Button disabled={!state && !channel && !accountId && !chatType} onClick={() => setParams(resetFilters)}>
          重置
        </Button>
      </Flex>
      {filters.error && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="筛选项加载失败" description={filters.error.message} />
      )}
      {queue.error && <LoadError error={queue.error} onRetry={queue.reload} />}
      <Table<TaskQueueRow>
        rowKey="id"
        columns={COLUMNS(drawer.open)}
        dataSource={queue.data?.items ?? []}
        loading={queue.loading}
        pagination={tablePagination(queue.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={queue.error ? '数据未加载，请先重试' : '队列是空的：没有队列中或执行中的任务'} /> }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `排队原因 · ${current.id}` : '排队原因'}
      >
        {current && <QueueReasonBody key={current.id} taskId={current.id} />}
      </DetailDrawer>
    </>
  );
}
