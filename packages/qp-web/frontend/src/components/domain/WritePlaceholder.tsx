import { useId } from 'react';
import type { LucideIcon } from 'lucide-react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';

export const WRITE_PENDING_HINT = '写链路待 W5';

/**
 * A write entry point that is intentionally not wired yet: always disabled, with the reason visible next to it
 * (a disabled button cannot show a hover tooltip reliably) and linked via aria-describedby.
 */
export function WritePlaceholder({
  label,
  icon,
  danger = false,
  hint = WRITE_PENDING_HINT,
}: {
  label: string;
  icon?: LucideIcon;
  danger?: boolean;
  hint?: string;
}) {
  const hintId = useId();
  return (
    <span className="qp-write-ph" data-write-placeholder="true" title={hint}>
      <Button size="sm" variant={danger ? 'danger-outline' : 'default'} disabled aria-describedby={hintId}>
        {icon ? <UiIcon icon={icon} size={14} /> : null}
        <span>{label}</span>
      </Button>
      <span id={hintId} className="qp-write-ph-hint">
        {hint}
      </span>
    </span>
  );
}
