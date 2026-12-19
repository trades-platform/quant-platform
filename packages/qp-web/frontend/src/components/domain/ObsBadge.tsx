import { statusText } from '@/lib/domain';
import { fmtTsUs } from '@/lib/time';
import type { ObsStatus } from '@/types/wire';

import { StatusDot, StatusPill } from './StatusPill';

export const OBS_TEXT = {
  OK: '正常',
  STALE: '采样过期',
  DISABLED: '未启用',
  UNOBSERVED: '未观测',
  ABSENT: '未提供（旧版 qp-exec）',
} as const;

/**
 * Observation status of a module. Only OK is a quiet dot; STALE/DISABLED/UNOBSERVED are distinct pills, and a
 * missing `obs` (older producer) is UNOBSERVED, never OK.
 */
export function ObsBadge({ obs, withTime = false }: { obs: ObsStatus | null | undefined; withTime?: boolean }) {
  const state = obs?.state;
  const badge =
    state === 'OK' ? (
      <StatusDot tone="ok" text={OBS_TEXT.OK} />
    ) : state === 'STALE' ? (
      <StatusPill kind="STALE" text={OBS_TEXT.STALE} />
    ) : state === 'DISABLED' ? (
      <StatusPill kind="DISABLED" text={OBS_TEXT.DISABLED} />
    ) : state === 'UNOBSERVED' ? (
      <StatusPill kind="UNOBSERVED" text={OBS_TEXT.UNOBSERVED} />
    ) : (
      <StatusPill kind="UNOBSERVED" text={OBS_TEXT.ABSENT} />
    );
  return (
    <span className="qp-obs" data-obs={state ?? 'ABSENT'}>
      {badge}
      {withTime && obs?.sampled_us ? <span className="qp-obs-time">采样 {fmtTsUs(obs.sampled_us).slice(11)}</span> : null}
    </span>
  );
}

/** Child/strategy process state: LIVE is a quiet dot, everything else is spelled out. */
export function ProcBadge({ state }: { state: string | null | undefined }) {
  switch (state) {
    case 'LIVE':
      return <StatusDot tone="ok" text={statusText('LIVE')} />;
    case 'STARTING':
      return <StatusPill kind="WARN" text={statusText('STARTING')} />;
    case 'EXITED':
      return <StatusPill kind="DANGER" text={statusText('EXITED')} />;
    case 'ABSENT':
      return <StatusDot tone="muted" text={statusText('ABSENT')} />;
    default:
      return <StatusPill kind="UNOBSERVED" text={statusText(state)} />;
  }
}

/** Account trading gate: open is quiet, closed is a high-contrast pill. */
export function GateBadge({ open }: { open: boolean }) {
  return open ? <StatusDot tone="ok" text={statusText('OPEN')} /> : <StatusPill kind="DANGER" text={statusText('CLOSED')} />;
}
