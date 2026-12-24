import { PlusOutlined } from '@ant-design/icons';
import { Alert, Button, Collapse, Descriptions, Divider, Empty, Flex, Pagination, Select, Space, Spin, Table, Typography } from 'antd';
import type { SelectProps } from 'antd';
import type { Columns } from '../types';
import { useEffect, useState } from 'react';
import { api } from '../api';
import { ChatRoleDialog } from '../components/ChatRoleDialog';
import { SessionReviewerEditor } from '../components/SessionReviewerEditor';
import { SessionRoleEditor } from '../components/SessionRoleEditor';
import { DetailDrawer, detailPlaceholder } from '../components/DetailDrawer';
import { DESCRIPTION_STYLES } from '../components/ConfigView';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { MarkdownBlock } from '../components/Markdown';
import { ChatTypeTag, DeliveryTag, TaskStateTag } from '../components/Tags';
import { formatDateTime, isPlainObject, toCount } from '../format';
import { DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS, pageCount, readFilter, useDrawerSelection, useRequest } from '../hooks';
import { CHAT_TYPE_LABELS, channelLabel, chatTypeLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { ChatRoleResult, Delivery, Page, SessionDetail, SessionRow, SessionTask } from '../types';
import { useRecordFilters } from '../useFilterOptions';

const { Text } = Typography;

const COLUMNS = (open: (row: SessionRow) => void): Columns<SessionRow> => [
  {
    title: '会话标识',
    dataIndex: 'session_id',
    render: (_: unknown, row: SessionRow) => (
      <RecordLink onClick={() => open(row)} title="查看会话任务">
        <span className="mono">{row.session_id}</span>
      </RecordLink>
    ),
  },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string) => value || '—' },
  { title: '会话类型', dataIndex: 'chat_type', render: (value: string) => <ChatTypeTag chatType={value} /> },
  { title: '会话名称', dataIndex: 'chat_name', ellipsis: true, render: (value: string | null) => value || '—' },
  { title: '会话 ID', dataIndex: 'chat_id', ellipsis: true, render: (value: string) => value || '—' },
  { title: '任务数', dataIndex: 'task_count', align: 'end', render: (value: number) => toCount(value) },
  { title: '最近活动', dataIndex: 'last_activity', render: (value: number | null) => formatDateTime(value) },
];

const CHAT_TYPE_OPTIONS = Object.entries(CHAT_TYPE_LABELS).map(([value, label]) => ({ value, label }));
const resetFilters = { channel: undefined, account_id: undefined, chat_type: undefined, page: undefined };

function Deliveries({ deliveries }: { deliveries: Delivery[] | null | undefined }) {
  if (!deliveries || deliveries.length === 0) {
    return (
      <div style={{ marginTop: 12 }}>
        <Text type="secondary">投递记录：暂无</Text>
      </div>
    );
  }
  return (
    <div style={{ marginTop: 12 }}>
      <Text type="secondary" style={{ display: 'block', marginBottom: 4 }}>
        投递记录（发往原会话的消息，按条列出）
      </Text>
      <Space wrap size={[4, 4]}>
        {deliveries.map((delivery, index) => (
          <DeliveryTag key={`${delivery.kind}-${delivery.status}-${index}`} kind={delivery.kind} status={delivery.status} />
        ))}
      </Space>
    </div>
  );
}

function TaskBody({ task }: { task: SessionTask }) {
  return (
    <div>
      <MarkdownBlock label="委托内容" source={task.request_text} empty="无" />
      <MarkdownBlock
        label="结果"
        source={task.result}
        empty="暂无结果（任务可能仍在执行或已失败）"
      />
      {task.detail && <MarkdownBlock label="详情（失败原因或补充说明）" source={task.detail} />}
      <Deliveries deliveries={task.deliveries} />
    </div>
  );
}

function TaskLabel({ task }: { task: SessionTask }) {
  return (
    <Space wrap size={8}>
      <Text code>{task.id}</Text>
      <TaskStateTag state={task.state} />
      <Text type="secondary">{formatDateTime(task.received)}</Text>
      {task.model ? (
        <Text type="secondary" ellipsis style={{ maxWidth: 260 }}>
          {task.model}
        </Text>
      ) : null}
    </Space>
  );
}

function SessionView({
  detail,
  loading,
  page,
  pageSize,
  onPageChange,
  onSaved,
}: {
  detail: SessionDetail;
  loading: boolean;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  /** Re-reads the session after its role or reviewer changed. */
  onSaved: () => void;
}) {
  const tasks: Page<SessionTask> = isPlainObject(detail.tasks)
    ? (detail.tasks as unknown as Page<SessionTask>)
    : { items: [], total: 0, page, page_size: pageSize };
  const items = Array.isArray(tasks.items) ? tasks.items : [];
  const total = toCount(tasks.total);
  return (
    <>
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={[
          { key: 'channel', label: '渠道', children: channelLabel(detail.channel) },
          { key: 'account', label: 'Bot', children: detail.account_id || '—' },
          { key: 'type', label: '会话类型', children: <ChatTypeTag chatType={detail.chat_type} /> },
          { key: 'name', label: '会话名称', children: detail.chat_name || '—' },
          { key: 'chat', label: '会话 ID', children: <Text copyable={{ text: detail.chat_id }}>{detail.chat_id || '—'}</Text> },
          { key: 'session', label: '会话标识', children: <Text copyable={{ text: detail.session_id }}>{detail.session_id}</Text> },
          {
            key: 'workspace',
            label: '工作区路径',
            children: detail.workspace_path ? (
              <Flex vertical gap={4}>
                <Text className="mono" copyable={{ text: detail.workspace_path }} style={{ wordBreak: 'break-all' }}>
                  {detail.workspace_path}
                </Text>
                {detail.workspace_path_source === 'configured' && <Text type="secondary">按当前数据目录推算</Text>}
              </Flex>
            ) : (
              <Text type="secondary">—（未记录）</Text>
            ),
          },
          { key: 'count', label: '任务数', children: toCount(detail.task_count) },
          { key: 'activity', label: '最近活动', children: formatDateTime(detail.last_activity) },
        ]}
      />
      <SessionRoleEditor sessionId={detail.session_id} onSaved={onSaved} />
      <SessionReviewerEditor sessionId={detail.session_id} accountId={detail.account_id} onSaved={onSaved} />
      <Divider titlePlacement="left">
        任务 <Text type="secondary">共 {total} 条</Text>
      </Divider>
      <Spin spinning={loading}>
        {items.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这个会话还没有任务" style={{ padding: '24px 0' }} />
        ) : (
          <Collapse
            size="small"
            items={items.map((task) => ({
              key: task.id,
              label: <TaskLabel task={task} />,
              children: <TaskBody task={task} />,
            }))}
          />
        )}
        {total > 0 && (
          <Flex justify="flex-end" style={{ marginTop: 16 }}>
            <Pagination
              size="small"
              current={page}
              pageSize={pageSize}
              total={total}
              onChange={onPageChange}
              showSizeChanger
              pageSizeOptions={PAGE_SIZE_OPTIONS}
              showTotal={(count) => `共 ${count} 条`}
            />
          </Flex>
        )}
      </Spin>
      <Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
        委托和结果按 Markdown 展示；“复制原文”保留原始格式。
      </Text>
    </>
  );
}

function SessionDetailBody({ sessionId }: { sessionId: string }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const state = useRequest(
    (signal) => api.session(sessionId, { page, page_size: pageSize }, { signal }),
    [sessionId, page, pageSize],
    { keepPreviousData: true },
  );
  const lastPage = pageCount(toCount(isPlainObject(state.data?.tasks) ? state.data.tasks.total : 0), pageSize);
  useEffect(() => {
    // Records may disappear between pages: fall back to the last page that still has tasks.
    if (page > lastPage) setPage(lastPage);
  }, [page, lastPage]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这个会话' });
  if (placeholder) return placeholder;
  const detail = state.data!;
  return (
    <>
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <SessionView
        detail={detail}
        loading={state.loading}
        page={page}
        pageSize={pageSize}
        onPageChange={(nextPage, nextSize) => {
          if (nextSize !== pageSize) {
            setPageSize(nextSize);
            setPage(1);
          } else {
            setPage(nextPage);
          }
        }}
        onSaved={state.reload}
      />
    </>
  );
}

export function SessionsPage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const chatType = readFilter(params, 'chat_type');
  const state = useRequest(
    (signal) => api.sessions({ page, page_size: pageSize, channel, account_id: accountId, chat_type: chatType }, { signal }),
    [page, pageSize, channel, accountId, chatType],
  );
  const filters = useRecordFilters();
  const drawer = useDrawerSelection<SessionRow>();
  // The assignment dialog stays mounted after its first use so it closes with its animation.
  const [dialogUsed, setDialogUsed] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  /** The session the last assignment mapped to; stays on screen until dismissed. */
  const [assigned, setAssigned] = useState<ChatRoleResult | null>(null);

  useEffect(() => {
    const data: Page<SessionRow> | undefined = state.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  const selectStyle: SelectProps['style'] = { maxWidth: '100%' };
  const current = drawer.current;

  return (
    <>
      <PageHeader
        title="会话记录"
        description="每个企微私聊或群聊对应的持久会话，点击会话查看任务与投递结果；会话角色和审核器可以单独指定，保存后即时生效。"
        extra={
          <>
            <Button
              icon={<PlusOutlined />}
              onClick={() => {
                setDialogUsed(true);
                setDialogOpen(true);
              }}
            >
              指定会话角色
            </Button>
            <RefreshButton loading={state.loading} onClick={state.reload} />
          </>
        }
      />
      {assigned && (
        <Alert
          type="success"
          showIcon
          closable
          style={{ marginBottom: 16 }}
          message="已指定会话角色，即时生效"
          description={`${chatTypeLabel(assigned.chatType)} ${assigned.chatId}（Bot ${assigned.accountId}）→ 角色 ${assigned.roleCode ?? '继承 Bot 默认角色'}${
            assigned.sessionId ? `；会话标识 ${assigned.sessionId}` : ''
          }`}
          onClose={() => setAssigned(null)}
        />
      )}
      <Flex wrap gap="small" align="center" style={{ marginBottom: 16 }}>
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
        <Button disabled={!channel && !accountId && !chatType} onClick={() => setParams(resetFilters)}>
          重置
        </Button>
      </Flex>
      {filters.error && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="筛选项加载失败" description={filters.error.message} />
      )}
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<SessionRow>
        rowKey="session_id"
        columns={COLUMNS(drawer.open)}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '没有符合条件的会话'} /> }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `${current.chat_name || chatTypeLabel(current.chat_type)} · ${current.account_id}` : '会话'}
        extra={current ? <ChatTypeTag chatType={current.chat_type} /> : undefined}
        notice="会话记录为只读；会话角色和审核器可以单独指定，保存后即时生效。"
      >
        {current && <SessionDetailBody key={current.session_id} sessionId={current.session_id} />}
      </DetailDrawer>
      {dialogUsed && (
        <ChatRoleDialog
          open={dialogOpen}
          onClose={() => setDialogOpen(false)}
          onSaved={(result) => {
            // The chat now has a record, so it shows up in the list.
            setAssigned(result);
            state.reload();
          }}
        />
      )}
    </>
  );
}
