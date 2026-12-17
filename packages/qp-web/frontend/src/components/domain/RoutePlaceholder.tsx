import { ScrollText } from 'lucide-react';
import type { ReactNode } from 'react';

import { UiIcon } from '@/components/ui/UiIcon';

import { PageMasthead } from './PageMasthead';

export interface RoutePlaceholderProps {
  readonly eyebrow: string;
  readonly title: string;
  readonly sub: ReactNode;
  /** Canonical view keys this page will consume. */
  readonly views: readonly string[];
}

/** Honest placeholder for a route whose business tables are not wired yet: no sample data, only its sources. */
export function RoutePlaceholder({ eyebrow, title, sub, views }: RoutePlaceholderProps) {
  return (
    <section aria-label={title} data-route-placeholder="true">
      <PageMasthead eyebrow={eyebrow} title={title} sub={sub} />
      <div className="qp-panel-quiet qp-placeholder">
        <div className="qp-section-head">
          <h2 className="qp-section-title">
            <UiIcon icon={ScrollText} size={16} />
            <span>本页数据来源</span>
          </h2>
        </div>
        <ul className="qp-placeholder-list">
          {views.map((v) => (
            <li key={v}>
              <code>{v}</code>
            </li>
          ))}
        </ul>
        <p className="qp-placeholder-note">页面结构已就绪；业务表格接入后直接读取以上视图，不展示示意数据。</p>
      </div>
    </section>
  );
}
