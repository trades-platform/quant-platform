import { useId, type ReactNode } from 'react';

import { staleReasonText } from '@/lib/domain';
import { fmtTsUs } from '@/lib/time';
import type { UsStr } from '@/lib/num';

import { StatusPill } from './StatusPill';

export interface StaleBoundaryProps {
  readonly stale: boolean;
  readonly sampleUs?: UsStr | string | null | undefined;
  readonly reason?: string | null | undefined;
  /** Extra corner badge, e.g. "未订阅（超出上限）". */
  readonly badge?: ReactNode;
  readonly children: ReactNode;
}

/** Shows STALE · last sample while keeping the data (and its DOM) mounted; LIVE↔STALE never remounts children. */
export function StaleBoundary({ stale, sampleUs, reason, badge, children }: StaleBoundaryProps) {
  const stampId = useId();
  const sample = fmtTsUs(sampleUs ?? null);
  const time = sample.length > 11 ? sample.slice(11) : sample;
  return (
    <div className="qp-stale-boundary" data-stale={stale ? 'true' : 'false'} aria-describedby={stale ? stampId : undefined}>
      {stale ? (
        <div className="qp-stale-stamp" id={stampId}>
          <StatusPill kind="STALE" text={`数据过期${reason ? ` · ${staleReasonText(reason)}` : ''} · 最近样本 ${time}`} />
          {badge}
        </div>
      ) : null}
      {children}
    </div>
  );
}
