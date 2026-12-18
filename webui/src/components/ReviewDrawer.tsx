import { Alert, Drawer, Flex, Typography } from 'antd';
import { createContext, useCallback, useContext, useState, type ReactNode } from 'react';
import { api } from '../api';
import { formatDateTime, formatDuration } from '../format';
import { FINISH_REASON_LABELS, channelLabel, reasonLabel } from '../labels';
import { useRequest } from '../hooks';
import type { ReviewDetail, ReviewRow } from '../types';
import { detailPlaceholder } from './DetailDrawer';
import { ConfigObject, type FieldRenderer } from './ConfigView';
import { OutcomeTag } from './Tags';

const { Text } = Typography;

type OpenReview = (id: number | string) => void;

const ReviewDrawerContext = createContext<OpenReview>(() => undefined);

/**
 * One review drawer for the whole app (review list, dashboard errors, reviewer detail).
 * The id is kept while closing so the content does not flash during the animation.
 */
export function ReviewDrawerProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<{ id: number | string; open: boolean } | null>(null);
  const openReview = useCallback<OpenReview>((id) => setState({ id, open: true }), []);
  const close = useCallback(() => setState((prev) => (prev?.open ? { ...prev, open: false } : prev)), []);
  return (
    <ReviewDrawerContext.Provider value={openReview}>
      {children}
      <Drawer open={state?.open ?? false} onClose={close} size={760} title="审核详情" destroyOnHidden>
        <Alert
          type="info"
          showIcon
          message="只读视图"
          description="管理台只展示后台数据，不会修改配置或运行状态。"
          style={{ marginBottom: 16 }}
        />
        {state && <ReviewDetailBody key={String(state.id)} id={state.id} />}
      </Drawer>
    </ReviewDrawerContext.Provider>
  );
}

export function useReviewDrawer(): OpenReview {
  return useContext(ReviewDrawerContext);
}

function finishReasonText(value: unknown): string {
  if (typeof value !== 'string') return '—';
  const label = FINISH_REASON_LABELS[value];
  return label ? `${label}（${value}）` : value;
}

const SUMMARY_RENDERERS: Record<string, FieldRenderer> = {
  id: (value) => <>{String(value ?? '—')}</>,
  outcome: (value) => <OutcomeTag outcome={String(value ?? '')} />,
  reason_code: (value) => <>{reasonLabel(typeof value === 'string' ? value : null)}</>,
  channel: (value) => <>{channelLabel(typeof value === 'string' ? value : null)}</>,
  elapsed_ms: (value) => <>{formatDuration(typeof value === 'number' ? value : null)}</>,
  started: (value) => <>{formatDateTime(typeof value === 'number' ? value : null)}</>,
  inbox_seq: (value) => <>{value === null || value === undefined ? '—（管理页测试）' : String(value)}</>,
};

/** Scalar part of a review row; shared by the review detail and the reviewer's "latest call". */
export function ReviewSummary({ row }: { row: ReviewRow }) {
  return (
    <ConfigObject
      emptyText="—"
      value={{
        id: row.id,
        started: row.started,
        channel: row.channel,
        account_id: row.account_id,
        model: row.model,
        outcome: row.outcome,
        reason_code: row.reason_code,
        elapsed_ms: row.elapsed_ms,
        inbox_seq: row.inbox_seq,
      }}
      renderers={SUMMARY_RENDERERS}
    />
  );
}

const DETAIL_RENDERERS: Record<string, FieldRenderer> = {
  ...SUMMARY_RENDERERS,
  http_status: (value) => <>{value === null || value === undefined ? '—' : String(value)}</>,
  finish_reason: (value) => <>{finishReasonText(value)}</>,
  prompt_sha256: (value) => (
    <Text style={{ wordBreak: 'break-all' }} copyable={typeof value === 'string' ? { text: value } : false}>
      {String(value ?? '—')}
    </Text>
  ),
};

function ReviewDetailBody({ id }: { id: number | string }) {
  const state = useRequest((signal) => api.review(id, { signal }), [id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这条审核记录' });
  if (placeholder) return placeholder;
  const detail = state.data!;
  const { http_status, finish_reason, usage, request_options, response, prompt_sha256 } = detail;
  const extra = Object.fromEntries(
    Object.entries({ http_status, finish_reason, prompt_sha256, usage, request_options, response }).filter(([, value]) => value !== undefined),
  );
  return (
    <Flex vertical gap="middle">
      <ReviewSummary row={detail} />
      <ConfigObject emptyText="—" value={extra} renderers={DETAIL_RENDERERS} />
    </Flex>
  );
}
