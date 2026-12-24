import { Alert, Button, Drawer, Result, Skeleton } from 'antd';
import type { ReactNode } from 'react';
import { ApiError } from '../api';
import type { RequestState } from '../hooks';

export interface DetailDrawerProps {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  extra?: ReactNode;
  /**
   * Line above the content. Omitted: the read-only notice. A drawer that also edits something
   * passes the sentence saying what can be changed; `null` shows no notice.
   */
  notice?: ReactNode;
  children?: ReactNode;
}

/**
 * Read-only detail drawer. Content is destroyed after closing so the next record starts fresh,
 * while the last record stays visible during the close animation.
 */
export function DetailDrawer({ open, onClose, title, extra, notice, children }: DetailDrawerProps) {
  return (
    <Drawer open={open} onClose={onClose} size={760} title={title} extra={extra} destroyOnHidden>
      {notice === undefined ? (
        <Alert type="info" showIcon message="只读视图" description="管理台只展示后台数据，不会修改配置或运行状态。" style={{ marginBottom: 16 }} />
      ) : notice ? (
        <Alert type="info" showIcon message={notice} style={{ marginBottom: 16 }} />
      ) : null}
      {children}
    </Drawer>
  );
}

interface DetailPlaceholderProps {
  state: RequestState<unknown>;
  onRetry?: () => void;
  notFoundTitle?: string;
}

/**
 * Plain helper (not a component): returns the Skeleton / Result to show while a detail is
 * loading or failed, or `null` once data is available.
 *
 *   const placeholder = detailPlaceholder({ state, onRetry: state.reload });
 *   if (placeholder) return placeholder;
 */
export function detailPlaceholder({ state, onRetry, notFoundTitle = '未找到这条记录' }: DetailPlaceholderProps): ReactNode {
  if (state.error && !state.data) {
    const missing = state.error instanceof ApiError && state.error.status === 404;
    return (
      <Result
        status={missing ? '404' : 'error'}
        title={missing ? notFoundTitle : '加载详情失败'}
        subTitle={state.error.message}
        extra={
          onRetry ? (
            <Button type="primary" onClick={onRetry}>
              重试
            </Button>
          ) : undefined
        }
      />
    );
  }
  if (!state.data) return <Skeleton active paragraph={{ rows: 8 }} />;
  return null;
}
