import { Alert, Button, Empty, Flex, Input, Select, Table } from 'antd';
import type { SelectProps } from 'antd';
import type { Columns } from '../types';
import { useEffect, useState } from 'react';
import { api } from '../api';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { formatDateTime } from '../format';
import { pageCount, readFilter, useRequest } from '../hooks';
import { channelLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { ImUserRow, Page } from '../types';
import { useRecordFilters } from '../useFilterOptions';

/** Names, aliases and departments come from the channel directory and are shown as plain text. */
const text = (value: string | null | undefined): string => value || '—';

const COLUMNS: Columns<ImUserRow> = [
  { title: '姓名', dataIndex: 'name', ellipsis: true, render: (value: string | null) => text(value) },
  { title: '别名', dataIndex: 'alias', ellipsis: true, render: (value: string | null) => text(value) },
  {
    title: '部门',
    dataIndex: 'departments',
    render: (value: string[]) => (Array.isArray(value) && value.length > 0 ? value.join('、') : '—'),
  },
  { title: '职务', dataIndex: 'position', ellipsis: true, render: (value: string | null) => text(value) },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string) => text(value) },
  {
    title: '人员标识',
    dataIndex: 'sender_id',
    render: (value: string) => <span className="mono">{text(value)}</span>,
  },
  { title: '验证时间', dataIndex: 'verified_at', render: (value: number | null) => formatDateTime(value) },
  { title: '刷新时间', dataIndex: 'refreshed_at', render: (value: number | null) => formatDateTime(value) },
];

const resetFilters = { channel: undefined, account_id: undefined, q: undefined, page: undefined };

export function ImUsersPage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const query = readFilter(params, 'q');
  const state = useRequest(
    (signal) => api.imUsers({ page, page_size: pageSize, channel, account_id: accountId, q: query }, { signal }),
    [page, pageSize, channel, accountId, query],
  );
  const filters = useRecordFilters();

  useEffect(() => {
    const data: Page<ImUserRow> | undefined = state.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  // The search box is a draft: Enter, the search icon or clear send the keyword to the URL.
  const [draft, setDraft] = useState(query ?? '');
  useEffect(() => setDraft(query ?? ''), [query]);

  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  const selectStyle: SelectProps['style'] = { maxWidth: '100%' };

  return (
    <>
      <PageHeader
        title="IM 用户"
        description="按桥接账号记录的 IM 发言人：姓名、别名、部门、职务与验证、刷新时间，仅供查看。"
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
        <Input.Search
          aria-label="姓名或别名"
          allowClear
          placeholder="姓名或别名"
          style={{ maxWidth: '100%', width: 240 }}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onSearch={(value) => setParams({ q: value.trim(), page: undefined })}
        />
        <Button disabled={!channel && !accountId && !query} onClick={() => setParams(resetFilters)}>
          重置
        </Button>
      </Flex>
      {filters.error && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="筛选项加载失败，部分下拉选项可能不完整"
          description={filters.error.message}
        />
      )}
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<ImUserRow>
        rowKey={(row) => JSON.stringify([row.account_id, row.sender_id])}
        columns={COLUMNS}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '没有符合条件的 IM 用户'} /> }}
      />
    </>
  );
}
