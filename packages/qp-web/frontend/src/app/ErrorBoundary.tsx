import { CircleAlert, RotateCw } from 'lucide-react';
import { Component, type ErrorInfo, type ReactNode } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';

interface Props {
  /** Changing this (e.g. the pathname) clears a caught error. */
  readonly resetKey: string;
  readonly children: ReactNode;
}

interface State {
  readonly error: Error | null;
  readonly key: string;
}

/** Contains a page crash inside <main>; the shell (identity, ribbon, receipts) stays usable. */
export class ErrorBoundary extends Component<Props, State> {
  override state: State = { error: null, key: this.props.resetKey };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    return props.resetKey !== state.key ? { error: null, key: props.resetKey } : null;
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('qp-web page crashed', error, info.componentStack);
  }

  override render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <section className="qp-crash" role="alert">
        <h1 className="qp-page-title" tabIndex={-1}>
          页面渲染出错
        </h1>
        <p className="qp-crash-text">
          <UiIcon icon={CircleAlert} size={16} />
          <span>
            本页显示失败，交易不受影响（qp-exec 独立运行）。错误：<code>{error.message}</code>
          </span>
        </p>
        <Button onClick={() => this.setState({ error: null })}>
          <UiIcon icon={RotateCw} size={14} />
          <span>重新渲染此页</span>
        </Button>
      </section>
    );
  }
}
