import { Alert, Drawer, Flex, Typography } from 'antd';
import { createContext, useCallback, useContext, useState, type ReactNode } from 'react';
import { api } from '../api';
import { formatDateTime, formatDuration, formatNumber, isPlainObject } from '../format';
import { FINISH_REASON_LABELS, channelLabel, reasonLabel } from '../labels';
import { useRequest } from '../hooks';
import type { Outcome, ReviewRow } from '../types';
import { detailPlaceholder } from './DetailDrawer';
import { ConfigObject, TextBlock, type FieldRenderer } from './ConfigView';
import { JsonBlock } from './JsonView';
import { OutcomeTag, ReviewerCell } from './Tags';

const { Text } = Typography;

type OpenReview = (id: number | string) => void;

const ReviewDrawerContext = createContext<OpenReview>(() => undefined);

/**
 * One review drawer for the whole app (review list and dashboard errors).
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

function timeoutText(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '—';
  return `${formatNumber(value)} 秒`;
}

function tokenText(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? formatNumber(value) : '—';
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

const CALL_RENDERERS: Record<string, FieldRenderer> = {
  http_status: (value) => <>{value === null || value === undefined ? '—' : String(value)}</>,
  finish_reason: (value) => <>{finishReasonText(value)}</>,
  // Usage keys end in `token`, which the generic scalar view would treat as a credential.
  prompt_tokens: tokenText,
  completion_tokens: tokenText,
  total_tokens: tokenText,
  reasoning_tokens: tokenText,
};

const REQUEST_RENDERERS: Record<string, FieldRenderer> = {
  timeout_seconds: timeoutText,
};

/** Scalar part of a review row. The model is left out: it only shows in the request section of the detail. */
function ReviewSummary({ row }: { row: ReviewRow }) {
  return (
    <ConfigObject
      emptyText="—"
      value={{
        id: row.id,
        started: row.started,
        channel: row.channel,
        account_id: row.account_id,
        reviewer_code: row.reviewer_code,
        outcome: row.outcome,
        reason_code: row.reason_code,
        elapsed_ms: row.elapsed_ms,
        inbox_seq: row.inbox_seq,
      }}
      // The reviewer's name is stored next to its code on the row, so this renderer reads the whole row.
      renderers={{ ...SUMMARY_RENDERERS, reviewer_code: () => <ReviewerCell code={row.reviewer_code} name={row.reviewer_name} /> }}
    />
  );
}

function AuditSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Flex vertical gap="small">
      <Text strong style={{ fontSize: 15 }}>
        {title}
      </Text>
      {children}
    </Flex>
  );
}

function AuditField({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Flex vertical gap={8}>
      <Text strong>{title}</Text>
      {children}
    </Flex>
  );
}

function hasContent(value: unknown): boolean {
  if (value === null || value === undefined || value === '') return false;
  if (isPlainObject(value)) return Object.keys(value).length > 0;
  return true;
}

function emptyConclusionText(outcome: Outcome): string {
  if (outcome === 'error') return '调用失败，没有取得有效的模型结论。';
  if (outcome === 'started') return '尚未记录模型结论：审核可能仍在进行，或进程已中止。';
  return '没有取得有效的模型结论。';
}

function ReviewDetailBody({ id }: { id: number | string }) {
  const state = useRequest((signal) => api.review(id, { signal }), [id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这条审核记录' });
  if (placeholder) return placeholder;
  const detail = state.data!;
  const { http_status, finish_reason, usage, request_options, response, request_payload, provider_response } = detail;
  const blockReason = response?.verdict === 'block' && typeof response.reason === 'string' ? response.reason : null;
  const conclusion =
    isPlainObject(response) && typeof response.verdict === 'string'
      ? { outcome: response.verdict, reason_code: typeof response.reason_code === 'string' ? response.reason_code : null }
      : null;
  const callStatus = Object.fromEntries(
    Object.entries({ http_status, finish_reason }).filter(([, value]) => hasContent(value)),
  );
  return (
    <Flex vertical gap="large">
      <AuditSection title="审核摘要">
        <ReviewSummary row={detail} />
      </AuditSection>

      <AuditSection title="请求">
        {/* The only place the model is shown: it is a detail of the technical call, not of who reviewed. */}
        <AuditField title="调用模型">
          <Text>{detail.model || '—'}</Text>
        </AuditField>
        <AuditField title="请求参数">
          {isPlainObject(request_options) && hasContent(request_options) ? (
            <ConfigObject value={request_options} renderers={REQUEST_RENDERERS} emptyText="—" />
          ) : (
            <Text type="secondary">没有保存请求参数。</Text>
          )}
        </AuditField>
        <AuditField title="请求体">
          {request_payload === null || request_payload === undefined ? (
            <Text type="secondary">该记录未保存完整请求体（旧版记录只保留请求参数与结构化结论）。</Text>
          ) : (
            <JsonBlock value={request_payload} sanitize={false} />
          )}
        </AuditField>
      </AuditSection>

      <AuditSection title="响应">
        <AuditField title="模型结论">
          {conclusion ? (
            <ConfigObject value={conclusion} renderers={SUMMARY_RENDERERS} emptyText="—" />
          ) : (
            <Text type="secondary">{emptyConclusionText(detail.outcome)}</Text>
          )}
        </AuditField>
        {blockReason && (
          <AuditField title="拦截说明">
            <TextBlock value={blockReason} />
          </AuditField>
        )}
        {Object.keys(callStatus).length > 0 && (
          <AuditField title="调用状态">
            <ConfigObject value={callStatus} renderers={CALL_RENDERERS} emptyText="—" />
          </AuditField>
        )}
        {isPlainObject(usage) && hasContent(usage) && (
          <AuditField title="Token 用量">
            <ConfigObject value={usage} renderers={CALL_RENDERERS} emptyText="—" />
          </AuditField>
        )}
        <AuditField title="上游响应">
          {provider_response != null ? (
            <JsonBlock value={provider_response} sanitize={false} />
          ) : (
            <Text type="secondary">{request_payload && http_status === null ? '调用未收到上游响应。' : '该记录未保存上游响应。'}</Text>
          )}
        </AuditField>
      </AuditSection>
    </Flex>
  );
}
