import { Alert, Button, Empty, Flex, Select, Table } from 'antd';
import type { SelectProps } from 'antd';
import type { Columns } from '../types';
import { useEffect } from 'react';
import { api } from '../api';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { useReviewDrawer } from '../components/ReviewDrawer';
import { OutcomeTag } from '../components/Tags';
import { formatDateTime, formatDuration } from '../format';
import { pageCount, readFilter, useRequest } from '../hooks';
import { OUTCOME_OPTIONS, channelLabel, reasonLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { Page, ReviewRow } from '../types';
import { useRecordFilters } from '../useFilterOptions';

const COLUMNS = (open: (id: number) => void): Columns<ReviewRow> => [
  {
    title: 'ID',
    dataIndex: 'id',
    render: (_: unknown, row: ReviewRow) => (
      <RecordLink onClick={() => open(row.id)} title="查看审核详情">
        {row.id}
      </RecordLink>
    ),
  },
  { title: '开始时间', dataIndex: 'started', render: (value: number) => formatDateTime(value) },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string | null) => value || '—' },
  { title: '模型', dataIndex: 'model', ellipsis: true, render: (value: string) => value || '—' },
  { title: '结果', dataIndex: 'outcome', render: (value: string) => <OutcomeTag outcome={value} /> },
  { title: '原因', dataIndex: 'reason_code', render: (value: string | null) => reasonLabel(value) },
  { title: '耗时', dataIndex: 'elapsed_ms', align: 'end', render: (value: number | null) => formatDuration(value) },
  {
    title: '入站序号',
    dataIndex: 'inbox_seq',
    align: 'end',
    render: (value: number | null) => value ?? '—（管理页测试）',
  },
];

const resetFilters = { channel: undefined, account_id: undefined, outcome: undefined, model: undefined, page: undefined };

export function ReviewsPage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const outcome = readFilter(params, 'outcome');
  const model = readFilter(params, 'model');
  const state = useRequest(
    (signal) => api.reviews({ page, page_size: pageSize, channel, account_id: accountId, outcome, model }, { signal }),
    [page, pageSize, channel, accountId, outcome, model],
  );
  const filters = useRecordFilters();
  const openReview = useReviewDrawer();

  useEffect(() => {
    const data: Page<ReviewRow> | undefined = state.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  const filterFailure = filters.error;
  const selectStyle: SelectProps['style'] = { maxWidth: '100%' };

  return (
    <>
      <PageHeader
        title="审核记录"
        description="每一次安全审核调用的结果、原因与耗时，点击 ID 查看请求与响应详情。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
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
          aria-label="结果"
          prefix="结果"
          allowClear
          placeholder="全部"
          style={{ ...selectStyle, width: 140 }}
          options={OUTCOME_OPTIONS}
          value={outcome}
          onChange={(value: string | undefined) => setParams({ outcome: value, page: undefined })}
        />
        <Select
          aria-label="模型"
          prefix="模型"
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="全部"
          style={{ ...selectStyle, width: 270 }}
          loading={filters.loading}
          options={filters.modelOptions}
          value={model}
          onChange={(value: string | undefined) => setParams({ model: value, page: undefined })}
        />
        <Button disabled={!channel && !accountId && !outcome && !model} onClick={() => setParams(resetFilters)}>
          重置
        </Button>
      </Flex>
      {filterFailure && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="筛选项加载失败，部分下拉选项可能不完整"
          description={filterFailure.message}
        />
      )}
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<ReviewRow>
        rowKey="id"
        columns={COLUMNS(openReview)}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '没有符合条件的审核记录'} /> }}
      />
    </>
  );
}
