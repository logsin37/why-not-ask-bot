import { ReloadOutlined } from '@ant-design/icons';
import { Alert, Button, Flex, Typography } from 'antd';
import type { MouseEvent, ReactNode } from 'react';
import { formatClock } from '../format';

const { Text, Title } = Typography;

export function PageHeader({ title, description, extra }: { title: ReactNode; description?: ReactNode; extra?: ReactNode }) {
  return (
    <div className="page-header">
      <div className="page-header-main">
        <Title level={4}>{title}</Title>
        {description && <Text type="secondary">{description}</Text>}
      </div>
      {extra && (
        <Flex wrap gap="small" align="center">
          {extra}
        </Flex>
      )}
    </div>
  );
}

export function RefreshButton({ loading, onClick }: { loading?: boolean; onClick: () => void }) {
  return (
    <Button icon={<ReloadOutlined />} loading={loading} onClick={onClick}>
      刷新
    </Button>
  );
}

export function LoadError({ error, onRetry, title = '加载失败' }: { error: Error; onRetry?: () => void; title?: string }) {
  return (
    <Alert
      type="error"
      showIcon
      role="alert"
      message={title}
      description={error.message}
      action={
        onRetry ? (
          <Button size="small" danger onClick={onRetry}>
            重试
          </Button>
        ) : undefined
      }
      style={{ marginBottom: 16 }}
    />
  );
}

/** Link-styled button used in the first table column; it is a real <button>, so it is keyboard reachable. */
export function RecordLink({
  onClick,
  children,
  title,
}: {
  onClick: (event: MouseEvent<HTMLElement>) => void;
  children: ReactNode;
  title?: string;
}) {
  return (
    <Button type="link" className="record-link" onClick={onClick} title={title}>
      <span className="ellipsis">{children}</span>
    </Button>
  );
}

export function UpdatedAt({ at }: { at: number | null }) {
  if (at === null) return null;
  return (
    <Text type="secondary" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
      更新于 {formatClock(at)}
    </Text>
  );
}
