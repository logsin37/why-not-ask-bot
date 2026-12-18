import { Button, Empty, Flex, Space, Table, Typography } from 'antd';
import type { Columns } from '../types';
import { useEffect } from 'react';
import { api } from '../api';
import { DetailDrawer, detailPlaceholder } from '../components/DetailDrawer';
import { ConfigObject, ConfigSection, ScalarValue, type FieldRenderer } from '../components/ConfigView';
import { LoadError, PageHeader, RecordLink, RefreshButton } from '../components/layout';
import { MarkdownPreviewButton, PromptSourceTag } from '../components/Markdown';
import { ReviewSummary, useReviewDrawer } from '../components/ReviewDrawer';
import { ConfiguredTag, OutcomeTag } from '../components/Tags';
import { formatDateTime, isLongText, isPlainObject, isScalar } from '../format';
import { pageCount, useDrawerSelection, useRequest } from '../hooks';
import { reasonLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { Page, ReviewRow, ReviewerDetail, ReviewerRow } from '../types';

const { Text, Paragraph } = Typography;

const SUMMARY_KEYS = ['id', 'name', 'model', 'base_url', 'has_key', 'timeout', 'key_env', 'custom_prompt'];

const RENDERERS = (reviewerId: string): Record<string, FieldRenderer> => ({
  has_key: (value) => <ConfiguredTag ok={value === true} />,
  custom_prompt: (value) =>
    typeof value === 'boolean' ? (
      <Space size={4} wrap>
        <PromptSourceTag source={value ? 'custom' : 'builtin'} />
        <MarkdownPreviewButton
          label="预览审核提示词"
          load={(signal) => api.reviewerPrompt(reviewerId, { signal })}
          renderMeta={(document) => <PromptSourceTag source={document.source} />}
        />
      </Space>
    ) : (
      <ScalarValue value={value} fieldKey="custom_prompt" emptyText="—" />
    ),
});

function LastCallLine({ call, onOpen }: { call: ReviewRow; onOpen: () => void }) {
  const outcome = typeof call.outcome === 'string' && call.outcome ? call.outcome : 'unknown';
  return (
    <Space size={4} wrap>
      <Text>{formatDateTime(call.started)}</Text>
      <OutcomeTag outcome={outcome} />
      {call.reason_code ? (
        <Text type="secondary" ellipsis style={{ maxWidth: 220 }}>
          {reasonLabel(call.reason_code)}
        </Text>
      ) : null}
      <Button type="link" size="small" onClick={onOpen}>
        详情
      </Button>
    </Space>
  );
}

const COLUMNS = (open: (row: ReviewerRow) => void, openReview: (id: number) => void): Columns<ReviewerRow> => [
  {
    title: 'ID',
    dataIndex: 'id',
    render: (_: unknown, row: ReviewerRow) => (
      <RecordLink onClick={() => open(row)} title={row.id}>
        {row.id}
      </RecordLink>
    ),
  },
  { title: '名称', dataIndex: 'name', render: (value: string | undefined) => value || '—' },
  { title: '模型', dataIndex: 'model', ellipsis: true, render: (value: string) => value || '—' },
  { title: '接口地址', dataIndex: 'base_url', ellipsis: true, render: (value: string | null | undefined) => value || '—' },
  { title: 'API Key', dataIndex: 'has_key', render: (value: boolean) => <ConfiguredTag ok={value === true} /> },
  {
    title: '同模型最近审核',
    dataIndex: 'last_call',
    render: (value: ReviewRow | null | undefined) => {
      if (!isPlainObject(value) || typeof value.id !== 'number') return <Text type="secondary">暂无记录</Text>;
      const call = value as unknown as ReviewRow;
      return <LastCallLine call={call} onOpen={() => openReview(call.id)} />;
    },
  },
];

function LatestCall({ row, call }: { row: ReviewerRow; call: ReviewRow }) {
  const openReview = useReviewDrawer();
  return (
    <div>
      <Text strong>同模型最近审核</Text>
      <Paragraph type="secondary" style={{ marginTop: 4, marginBottom: 8 }}>
        审核记录只保存模型名、不保存接口地址，因此这里是使用相同模型「{row.model}」的最近一次审核，可能来自之前配置过的其他接口。
      </Paragraph>
      <ReviewSummary row={call} />
      <Button style={{ marginTop: 12 }} onClick={() => openReview(call.id)}>
        查看审核详情
      </Button>
    </div>
  );
}

function ReviewerDetailBody({ detail }: { detail: ReviewerDetail }) {
  const call = isPlainObject(detail.last_call) && typeof detail.last_call.id === 'number' ? (detail.last_call as unknown as ReviewRow) : null;
  const scalars: Record<string, unknown> = {};
  const others: Array<[string, unknown]> = [];
  for (const key of SUMMARY_KEYS) {
    if (key in detail && isScalar(detail[key]) && !isLongText(detail[key])) scalars[key] = detail[key];
  }
  for (const [key, value] of Object.entries(detail)) {
    if (key in scalars || key === 'last_call') continue;
    others.push([key, value]);
  }
  return (
    <Flex vertical gap="middle">
      <ConfigObject value={scalars} renderers={RENDERERS(detail.id)} emptyText="—" />
      {call ? <LatestCall row={detail} call={call} /> : <Text type="secondary">暂无「{detail.model}」的审核记录。</Text>}
      {others.map(([key, value]) => (
        <ConfigSection key={key} fieldKey={key} value={value} />
      ))}
    </Flex>
  );
}

function ReviewerDetail({ reviewer }: { reviewer: ReviewerRow }) {
  const state = useRequest((signal) => api.reviewer(reviewer.id, { signal }), [reviewer.id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这个审核器' });
  if (placeholder) return placeholder;
  return <ReviewerDetailBody detail={state.data!} />;
}

export function ReviewersPage() {
  const { page, pageSize, onPageChange, setParams } = usePaging();
  const state = useRequest((signal) => api.reviewers({ page, page_size: pageSize }, { signal }), [page, pageSize]);
  const drawer = useDrawerSelection<ReviewerRow>();
  const openReview = useReviewDrawer();

  useEffect(() => {
    const data: Page<ReviewerRow> | undefined = state.data;
    if (data && data.items.length === 0 && data.total > 0 && page > 1) {
      setParams({ page: pageCount(data.total, pageSize) });
    }
  }, [state.data, page, pageSize, setParams]);

  const current = drawer.current;
  return (
    <>
      <PageHeader
        title="审核器管理"
        description="安全审核接口的配置状态；密钥只显示是否已配置。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<ReviewerRow>
        rowKey="id"
        columns={COLUMNS(drawer.open, openReview)}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '还没有配置审核器'} /> }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `审核器 ${current.id}` : '审核器'}
        extra={current ? <ConfiguredTag ok={current.has_key === true} /> : undefined}
      >
        {current && <ReviewerDetail key={current.id} reviewer={current} />}
      </DetailDrawer>
    </>
  );
}
