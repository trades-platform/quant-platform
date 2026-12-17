import type { LucideIcon } from 'lucide-react';
import type { ReactNode } from 'react';

import { UiIcon } from '@/components/ui/UiIcon';
import type { UsStr } from '@/lib/num';

import { StaleBoundary } from './StaleBoundary';

/**
 * A further table derived from a view that already has its ViewFrame (one data-view-key per view): it only
 * mirrors that view's STALE framing.
 */
export function SubSection({
  title,
  icon,
  stale,
  sampleUs = null,
  actions,
  testId,
  children,
}: {
  title: ReactNode;
  icon: LucideIcon;
  stale: boolean;
  sampleUs?: UsStr | string | null | undefined;
  actions?: ReactNode;
  testId?: string;
  children: ReactNode;
}) {
  return (
    <section className="qp-panel-quiet qp-subsection" data-testid={testId}>
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={icon} size={16} />
          <span>{title}</span>
        </h2>
        {actions}
      </div>
      <StaleBoundary stale={stale} sampleUs={sampleUs}>
        {children}
      </StaleBoundary>
    </section>
  );
}
