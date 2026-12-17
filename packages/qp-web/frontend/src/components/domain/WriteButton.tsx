import type { LucideIcon } from 'lucide-react';
import { useId } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';

export interface WriteButtonGate {
  readonly enabled: boolean;
  readonly reason: string | null;
}

/**
 * Entry button of a gated write. When the §4.6 gate (or a CAS precondition) refuses, the button is disabled and
 * the reason is printed next to it (a disabled button cannot show a hover tooltip reliably), linked via
 * aria-describedby. Clicking only opens the confirm dialog; nothing is ever sent from here.
 */
export function WriteButton({
  label,
  icon,
  gate,
  onClick,
  danger = false,
  size = 'sm',
  testId,
}: {
  label: string;
  icon?: LucideIcon;
  gate: WriteButtonGate;
  onClick: () => void;
  danger?: boolean;
  size?: 'sm' | 'md';
  testId?: string;
}) {
  const whyId = useId();
  const why = gate.enabled ? null : (gate.reason ?? '当前不可用');
  return (
    <span className="qp-write-btn" data-write-gate={gate.enabled ? 'enabled' : 'disabled'} data-testid={testId}>
      <Button
        size={size}
        variant={danger ? 'danger-outline' : 'default'}
        disabled={!gate.enabled}
        aria-describedby={why ? whyId : undefined}
        onClick={onClick}
      >
        {icon ? <UiIcon icon={icon} size={14} /> : null}
        <span>{label}</span>
      </Button>
      {why ? (
        <span id={whyId} className="qp-write-why" data-testid={testId ? `${testId}-why` : undefined}>
          {why}
        </span>
      ) : null}
    </span>
  );
}
