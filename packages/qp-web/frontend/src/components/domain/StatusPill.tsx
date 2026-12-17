import {
  Ban,
  CircleAlert,
  CircleCheck,
  CircleHelp,
  Clock3,
  EyeOff,
  OctagonAlert,
  TriangleAlert,
  type LucideIcon,
} from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';

export type PillKind =
  | 'OK'
  | 'WARN'
  | 'DANGER'
  | 'UNKNOWN'
  | 'MANUAL_HOLD'
  | 'STALE'
  | 'DISABLED'
  | 'UNOBSERVED';

const META: Record<PillKind, { icon: LucideIcon; label: string }> = {
  OK: { icon: CircleCheck, label: 'OK' },
  WARN: { icon: TriangleAlert, label: 'WARN' },
  DANGER: { icon: CircleAlert, label: 'DANGER' },
  UNKNOWN: { icon: CircleHelp, label: 'UNKNOWN' },
  MANUAL_HOLD: { icon: OctagonAlert, label: 'MANUAL_HOLD' },
  STALE: { icon: Clock3, label: 'STALE' },
  DISABLED: { icon: Ban, label: 'DISABLED' },
  UNOBSERVED: { icon: EyeOff, label: 'UNOBSERVED' },
};

export function StatusPill({ kind, text, title }: { kind: PillKind; text?: string; title?: string }) {
  const m = META[kind];
  return (
    <span className="qp-pill" data-kind={kind} title={title}>
      <UiIcon icon={m.icon} size={14} />
      <span>{text ?? m.label}</span>
    </span>
  );
}

export function StatusDot({ tone, text }: { tone: 'ok' | 'muted' | 'warn' | 'danger'; text: string }) {
  return (
    <span className="qp-dot-status" data-dot={tone}>
      <span className="qp-dot" aria-hidden="true" />
      <span>{text}</span>
    </span>
  );
}
