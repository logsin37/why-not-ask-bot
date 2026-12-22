import { DownloadOutlined, EyeOutlined } from '@ant-design/icons';
import { Alert, Button, Empty, Flex, Popover, Select, Space, Table, Tag, Tooltip, Typography } from 'antd';
import { useEffect, useState } from 'react';
import { api, downloadAttachment } from '../api';
import { AttachmentPreview } from '../components/AttachmentPreviewDrawer';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { ChatTypeTag } from '../components/Tags';
import { formatDateTime } from '../format';
import { pageCount, readFilter, useDrawerSelection, useRequest } from '../hooks';
import { ATTACHMENT_STATUS_OPTIONS, ATTACHMENT_STATUS_TAGS, CHAT_TYPE_LABELS, channelLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { AttachmentRow, Columns, Page } from '../types';
import { useRecordFilters } from '../useFilterOptions';

const { Text } = Typography;

const CHAT_TYPE_OPTIONS = Object.entries(CHAT_TYPE_LABELS).map(([value, label]) => ({ value, label }));
const resetFilters = { channel: undefined, account_id: undefined, status: undefined, chat_type: undefined, page: undefined };

/** Only three delivery states are shown; the real reason behind 错误 is one click away. */
function StatusTag({ row }: { row: AttachmentRow }) {
  const spec = ATTACHMENT_STATUS_TAGS[row.status] ?? ATTACHMENT_STATUS_TAGS.error;
  const tag = <Tag color={spec.color}>{spec.text}</Tag>;
  if (row.status !== 'error') return tag;
  return (
    <Popover
      trigger="click"
      title="错误原因"
      content={<div className="attachment-error-detail">{row.detail || '未记录具体原因。'}</div>}
    >
      <button type="button" className="attachment-status-button" aria-label="查看错误原因" aria-haspopup="dialog">
        {tag}
      </button>
    </Popover>
  );
}

const COLUMNS = (
  open: (row: AttachmentRow) => void,
  download: (row: AttachmentRow) => void,
  downloadingId: AttachmentRow['id'] | undefined,
): Columns<AttachmentRow> => [
  { title: '附件名', dataIndex: 'name', ellipsis: true },
  {
    title: '相对附件路径',
    dataIndex: 'path',
    ellipsis: true,
    render: (value: string) => (value ? <span className="mono">{value}</span> : '—'),
  },
  {
    title: '任务 ID',
    dataIndex: 'task_id',
    render: (value: string | null) =>
      value ? (
        <Text className="mono" copyable={{ text: value }}>
          {value}
        </Text>
      ) : (
        '—'
      ),
  },
  { title: '登记时间', dataIndex: 'registered_at', render: (value: number | null) => formatDateTime(value) },
  { title: '投递状态', dataIndex: 'status', render: (_: unknown, row: AttachmentRow) => <StatusTag row={row} /> },
  {
    title: '会话标识',
    dataIndex: 'chat_key',
    ellipsis: true,
    render: (value: string | null) => (value ? <span className="mono">{value}</span> : '—'),
  },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string) => value || '—' },
  { title: '会话类型', dataIndex: 'chat_type', render: (value: string) => <ChatTypeTag chatType={value} /> },
  { title: '会话名称', dataIndex: 'chat_name', ellipsis: true, render: (value: string | null) => value || '—' },
  { title: '渠道会话 ID', dataIndex: 'chat_id', ellipsis: true },
  {
    title: '操作',
    key: 'actions',
    fixed: 'right',
    width: 96,
    render: (_: unknown, row: AttachmentRow) => (
      <Space size={0}>
        <Tooltip title="预览">
          <Button
            type="text"
            size="small"
            icon={<EyeOutlined />}
            aria-label={`预览 ${row.name}`}
            aria-haspopup="dialog"
            onClick={() => open(row)}
          />
        </Tooltip>
        <Tooltip title="下载">
          <Button
            type="text"
            size="small"
            icon={<DownloadOutlined />}
            aria-label={`下载 ${row.name}`}
            loading={downloadingId === row.id}
            onClick={() => download(row)}
          />
        </Tooltip>
      </Space>
    ),
  },
];

export function AttachmentsPage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const status = readFilter(params, 'status');
  const chatType = readFilter(params, 'chat_type');
  const filters = useRecordFilters();
  const state = useRequest(
    (signal) =>
      api.attachments({ page, page_size: pageSize, channel, account_id: accountId, status, chat_type: chatType }, { signal }),
    [page, pageSize, channel, accountId, status, chatType],
  );
  const drawer = useDrawerSelection<AttachmentRow>();
  const [downloadingId, setDownloadingId] = useState<AttachmentRow['id']>();
  const [downloadError, setDownloadError] = useState<string | null>(null);

  useEffect(() => {
    const data: Page<AttachmentRow> | undefined = state.data;
    // Attachments may disappear between pages: fall back to the last page that still has rows.
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  const download = async (row: AttachmentRow) => {
    setDownloadingId(row.id);
    setDownloadError(null);
    try {
      await downloadAttachment(row.id, row.name);
    } catch (error) {
      setDownloadError(error instanceof Error ? error.message : String(error));
    } finally {
      setDownloadingId(undefined);
    }
  };

  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  return (
    <>
      <PageHeader
        title="附件"
        description="Bot 发往会话的附件登记。点击眼睛预览，点击下载图标保存原文件；投递状态为错误时点击查看原因。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      <Flex wrap gap="small" align="center" style={{ marginBottom: 12 }}>
        <Select aria-label="渠道" prefix="渠道" allowClear placeholder="全部" style={{ width: 150 }}
          options={filters.channelOptions} loading={filters.loading} value={channel}
          onChange={(value) => setParams({ channel: value, account_id: undefined, page: undefined })} />
        <Select aria-label="Bot" prefix="Bot" allowClear showSearch optionFilterProp="label" placeholder="全部"
          style={{ width: 220 }} options={botOptions} loading={filters.loading} value={accountId}
          onChange={(value) => setParams({ account_id: value, page: undefined })} />
        <Select aria-label="投递状态" prefix="状态" allowClear placeholder="全部" style={{ width: 136 }}
          options={ATTACHMENT_STATUS_OPTIONS} value={status}
          onChange={(value) => setParams({ status: value, page: undefined })} />
        <Select aria-label="会话类型" prefix="会话" allowClear placeholder="全部" style={{ width: 132 }}
          options={CHAT_TYPE_OPTIONS} value={chatType}
          onChange={(value) => setParams({ chat_type: value, page: undefined })} />
        <Button disabled={!channel && !accountId && !status && !chatType} onClick={() => setParams(resetFilters)}>
          重置
        </Button>
      </Flex>
      {filters.error && <Alert type="warning" showIcon style={{ marginBottom: 12 }} message="筛选项加载失败" description={filters.error.message} />}
      {downloadError && (
        <Alert type="error" showIcon role="alert" closable style={{ marginBottom: 12 }} message="下载失败"
          description={downloadError} onClose={() => setDownloadError(null)} />
      )}
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<AttachmentRow> rowKey="id" size="small" columns={COLUMNS(drawer.open, download, downloadingId)}
        dataSource={state.data?.items ?? []} loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)} scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '没有符合条件的附件'} /> }} />
      <AttachmentPreview open={drawer.isOpen} row={drawer.current} onClose={drawer.close} />
    </>
  );
}
