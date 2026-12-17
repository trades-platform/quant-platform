// Monotonic qp-web clock estimator: anchors on the server's `web_now_us` plus local
// `performance.now()` delta. Never uses browser wall clock for freshness; fails closed
// if the monotonic source ever moves backwards.

import { isDecStr, toBig, type UsStr } from '../num/dec';

export type MonoNow = () => number;

export class MonotonicClock {
  private readonly nowMono: MonoNow;
  private baseWebUs: bigint | null = null;
  private baseMono: number | null = null;

  constructor(nowMono: MonoNow = () => performance.now()) {
    this.nowMono = nowMono;
  }

  /** Anchor qp-web clock from an event's `web_now_us` or `/api/meta`'s `server_us`. */
  anchor(webNowUs: UsStr | string | null | undefined): void {
    if (!isDecStr(webNowUs)) return;
    this.baseWebUs = toBig(webNowUs);
    this.baseMono = this.nowMono();
  }

  reset(): void {
    this.baseWebUs = null;
    this.baseMono = null;
  }

  /** Estimated qp-web time in microseconds (BigInt), or null if unanchored or clock reversed. */
  estimatedBigUs(): bigint | null {
    if (this.baseWebUs === null || this.baseMono === null) return null;
    const elapsedMs = this.nowMono() - this.baseMono;
    if (!(elapsedMs >= 0)) return null;
    return this.baseWebUs + BigInt(Math.floor(elapsedMs * 1000));
  }

  /** Estimated qp-web time as a branded microsecond decimal string, or null. */
  estimatedUs(): UsStr | null {
    const big = this.estimatedBigUs();
    return big === null ? null : (big.toString() as UsStr);
  }

  /** Age in milliseconds from an earlier qp-exec/qp-web microsecond timestamp, or null. */
  ageMsSince(earlierUs: UsStr | string | null | undefined): number | null {
    if (!isDecStr(earlierUs)) return null;
    const now = this.estimatedBigUs();
    if (now === null) return null;
    const d = (now - toBig(earlierUs)) / 1000n;
    if (d < 0n || d > BigInt(Number.MAX_SAFE_INTEGER)) return null;
    return Number(d);
  }
}
