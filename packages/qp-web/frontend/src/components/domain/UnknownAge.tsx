import { useClock } from '@/hooks/useRealtime';
import { ageMsBetween, fmtStopwatchMs } from '@/lib/time';
import type { UsStr } from '@/lib/num';

/** 1s leaf: how long the oldest UNKNOWN order has been pending (mm:ss, tabular, fixed width). */
export function UnknownAge({ sinceUs }: { sinceUs: UsStr | string | null | undefined }) {
  const clock = useClock();
  const ms = sinceUs ? ageMsBetween(clock.webNowUs, sinceUs) : null;
  return <span className="qp-stopwatch">{fmtStopwatchMs(ms)}</span>;
}
