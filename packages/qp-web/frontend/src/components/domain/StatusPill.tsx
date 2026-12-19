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
  OK: { icon: CircleCheck, label: '正常' },
  WARN: { icon: TriangleAlert, label: '警告' },
  DANGER: { icon: CircleAlert, label: '异常' },
  UNKNOWN: { icon: CircleHelp, label: '未知' },
  MANUAL_HOLD: { icon: OctagonAlert, label: '人工锁门' },
  STALE: { icon: Clock3, label: '数据过期' },
  DISABLED: { icon: Ban, label: '未启用' },
  UNOBSERVED: { icon: EyeOff, label: '未观测' },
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
