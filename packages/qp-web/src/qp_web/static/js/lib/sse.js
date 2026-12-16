// SSE watchdog (ARCH-FINAL §5.3). The clock source is injected so the logic is
// testable; in the page it is performance.now(). The browser wall clock is
// never used for freshness: "web now" is estimated from the last event's
// web_now_us plus local monotonic time since it arrived.
import { isDecStr, toBig } from './decimal.js';

export const STREAM_DEAD_MS = 20_000;
export const L2_STALE_MS = 5_000;
export const RECONNECT_BACKOFF_MS = Object.freeze([1_000, 2_000, 5_000]);
export const CAPACITY_RETRY_MS = 30_000;

export class Watchdog {
  constructor(nowMono) {
    this.nowMono = nowMono;
    this.lastEventMono = null;
    this.webNowUs = null; // BigInt
    this.webNowMono = null;
    this.l2FreshUs = null; // BigInt
    this.attempt = 0;
  }

  /** Feed any SSE event (name + parsed data). */
  feed(name, data) {
    const now = this.nowMono();
    this.lastEventMono = now;
    if (data && isDecStr(data.web_now_us)) {
      this.webNowUs = toBig(data.web_now_us);
      this.webNowMono = now;
    }
    if (data && (name === 'fresh' || name === 'ping' || name === 'link')) {
      this.l2FreshUs = isDecStr(data.l2_fresh_us) ? toBig(data.l2_fresh_us) : null;
    }
    if (name === 'hello') this.attempt = 0;
  }

  streamDead() {
    return this.lastEventMono === null || this.nowMono() - this.lastEventMono > STREAM_DEAD_MS;
  }

  /** Estimated qp-web clock in microseconds (BigInt) or null before the first timed event. */
  estimatedWebNowUs() {
    if (this.webNowUs === null) return null;
    const elapsedUs = BigInt(Math.max(0, Math.floor((this.nowMono() - this.webNowMono) * 1000)));
    return this.webNowUs + elapsedUs;
  }

  /** L2 freshness age in ms (Number) or null when unknown. */
  l2AgeMs() {
    const now = this.estimatedWebNowUs();
    if (now === null || this.l2FreshUs === null) return null;
    const d = (now - this.l2FreshUs) / 1000n;
    return d < 0n ? 0 : Number(d);
  }

  /** All views render stale when L2 freshness is unknown or older than 5 s. */
  l2Stale() {
    const age = this.l2AgeMs();
    return age === null || age > L2_STALE_MS;
  }

  nextBackoffMs() {
    const ms = RECONNECT_BACKOFF_MS[Math.min(this.attempt, RECONNECT_BACKOFF_MS.length - 1)];
    this.attempt += 1;
    return ms;
  }
}

/**
 * Transport state shown in the top bar:
 *   'stream'       SSE alive
 *   'no_stream'    SSE down but /api/meta answers -> "未接入实时", all views stale
 *   'capacity'     server refused the stream (4 consoles open)
 *   'console_down' neither SSE nor /api/meta answers -> "控制台已断开"
 */
export function transportState({ streamAlive, metaOk, capacity }) {
  if (streamAlive) return 'stream';
  if (capacity) return 'capacity';
  return metaOk ? 'no_stream' : 'console_down';
}
