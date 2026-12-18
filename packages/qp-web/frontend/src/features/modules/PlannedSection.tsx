import { CircleDashed, type LucideIcon } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';

/**
 * A fixed slot for a qp-data inspection/maintenance feature that is not wired yet. Static text only: it issues no
 * request and offers no button.
 */
export function PlannedSection({ id, title, detail, icon = CircleDashed }: { id: string; title: string; detail: string; icon?: LucideIcon }) {
  return (
    <section className="qp-panel-quiet qp-subsection" data-testid={`planned-${id}`} aria-label={title}>
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={icon} size={16} />
          <span>{title}</span>
        </h2>
      </div>
      <p className="qp-module-quiet">{`未接入（M1）· 规划中：${detail}`}</p>
    </section>
  );
}
