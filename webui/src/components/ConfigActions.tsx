import { Alert, Button, Popconfirm, Tooltip } from 'antd';
import type { ButtonProps } from 'antd';
import type { MouseEvent, ReactNode } from 'react';

interface RowActionProps {
  label: ReactNode;
  icon?: ButtonProps['icon'];
  danger?: boolean;
  loading?: boolean;
  disabled?: boolean;
  /** Tooltip shown while disabled; says what has to happen first. */
  disabledReason?: ReactNode;
  onClick: (event: MouseEvent<HTMLElement>) => void;
}

const noop = (): void => undefined;

/** Link-styled table action. A disabled button sits in a span so its tooltip still opens. */
export function RowAction({ label, icon, danger, loading, disabled, disabledReason, onClick }: RowActionProps) {
  const button = (
    <Button type="link" size="small" icon={icon} danger={danger} loading={loading} disabled={disabled} onClick={onClick}>
      {label}
    </Button>
  );
  return disabled && disabledReason ? (
    <Tooltip title={disabledReason}>
      <span style={{ display: 'inline-flex' }}>{button}</span>
    </Tooltip>
  ) : (
    button
  );
}

interface ConfirmRowActionProps extends Omit<RowActionProps, 'onClick'> {
  title: ReactNode;
  description?: ReactNode;
  confirmText?: string;
  onConfirm: () => void;
}

/**
 * Row action behind a confirmation. A disabled action keeps its reason as a tooltip and never
 * opens the confirmation.
 */
export function ConfirmRowAction({ title, description, confirmText = '确定', onConfirm, disabled, danger, loading, icon, label, disabledReason }: ConfirmRowActionProps) {
  if (disabled) return <RowAction label={label} icon={icon} danger={danger} disabled disabledReason={disabledReason} onClick={noop} />;
  return (
    <Popconfirm
      title={title}
      description={description}
      okText={confirmText}
      cancelText="取消"
      okButtonProps={{ danger }}
      onConfirm={onConfirm}
    >
      <Button type="link" size="small" icon={icon} danger={danger} loading={loading}>
        {label}
      </Button>
    </Popconfirm>
  );
}

/** A write the backend refused (for example a record that is still referenced), kept on screen until dismissed. */
export function ActionErrorAlert({ error, onClose, title = '操作失败' }: { error: Error | undefined; onClose?: () => void; title?: string }) {
  if (!error) return null;
  return (
    <Alert
      type="error"
      showIcon
      role="alert"
      closable={Boolean(onClose)}
      onClose={onClose}
      message={title}
      description={error.message}
      style={{ marginBottom: 16 }}
    />
  );
}
