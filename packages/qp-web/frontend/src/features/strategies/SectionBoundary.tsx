import { CircleAlert } from 'lucide-react';
import { Component, type ErrorInfo, type ReactNode } from 'react';

import { UiIcon } from '@/components/ui/UiIcon';

interface State {
  readonly error: Error | null;
}

export interface SectionBoundaryProps {
  readonly label: string;
  /** Rendered above the error line so a failed page body still shows its heading. */
  readonly head?: ReactNode;
  readonly children: ReactNode;
}

/** Contains a render failure to its own section: the page heading and the other sections stay usable. */
export class SectionBoundary extends Component<SectionBoundaryProps, State> {
  override state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`[qp-web] ${this.props.label} 渲染失败`, error, info.componentStack);
  }

  override render() {
    if (this.state.error) {
      return (
        <>
          {this.props.head}
          <div className="qp-frame-line" data-tone="danger" role="alert">
            <UiIcon icon={CircleAlert} size={16} />
            <span>
              {this.props.label}渲染失败 · <code>{this.state.error.name}</code>（不影响其他区块；刷新页面后重试）
            </span>
          </div>
        </>
      );
    }
    return this.props.children;
  }
}
