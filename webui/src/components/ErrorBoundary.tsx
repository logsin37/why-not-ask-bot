import { Alert, Button } from 'antd';
import { Component, type ErrorInfo, type ReactNode } from 'react';

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/** Keeps a rendering bug on one page from blanking the whole admin shell. */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: unknown): State {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('管理台页面渲染出错', error, info.componentStack);
  }

  render(): ReactNode {
    if (!this.state.error) return this.props.children;
    return (
      <Alert
        type="error"
        showIcon
        message="页面渲染出错"
        description={`${this.state.error.message}。可以重新加载页面；如果持续出现，请把这条信息反馈给维护者。`}
        action={
          <Button size="small" danger onClick={() => window.location.reload()}>
            重新加载
          </Button>
        }
      />
    );
  }
}
