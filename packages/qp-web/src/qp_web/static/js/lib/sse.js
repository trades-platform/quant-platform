// SSE watchdog (ARCH-FINAL §5.3). The clock source is injected so the logic is
// testable; in the page it is performance.now(). The browser wall clock is
// never used for freshness: "web now" is estimated from the last event's
// web_now_us plus local monotonic time since it arrived.
import { isDecStr, toBig } from './decimal.js';

export const STREAM_DEAD_MS = 20_000;
export const EXEC_STALE_MS = 5_000;
export const RECONNECT_BACKOFF_MS = Object.freeze([1_000, 2_000, 5_000]);
export const CAPACITY_RETRY_MS = 30_000;

export class Watchdog {
  constructor(nowMono) {
    this.nowMono = nowMono;
    this.lastEventMono = null;
    this.webNowUs = null; // BigInt
    this.webNowMono = null;
    this.execFreshUs = null; // BigInt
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
      this.execFreshUs = isDecStr(data.exec_fresh_us) ? toBig(data.exec_fresh_us) : null;
    }
    if (name === 'hello') this.attempt = 0;
  }

  /** Dead when no event yet, when silent > 20 s, or when the monotonic clock went backwards (fail closed). */
  streamDead() {
    if (this.lastEventMono === null) return true;
    const dt = this.nowMono() - this.lastEventMono;
    return dt < 0 || dt > STREAM_DEAD_MS;
  }

  reset() {
    this.lastEventMono = null;
    this.webNowUs = null;
    this.webNowMono = null;
    this.execFreshUs = null;
  }

  /** Estimated qp-web clock in microseconds (BigInt) or null before the first timed event. */
  estimatedWebNowUs() {
    if (this.webNowUs === null) return null;
    const elapsedMs = this.nowMono() - this.webNowMono;
    if (!(elapsedMs >= 0)) return null;
    return this.webNowUs + BigInt(Math.floor(elapsedMs * 1000));
  }

  /** qp-exec freshness age in ms (Number) or null when unknown. */
  execAgeMs() {
    const now = this.estimatedWebNowUs();
    if (now === null || this.execFreshUs === null) return null;
    const d = (now - this.execFreshUs) / 1000n;
    if (d < 0n || d > BigInt(Number.MAX_SAFE_INTEGER)) return null;
    return Number(d);
  }

  /** All views render stale when qp-exec freshness is unknown or older than 5 s. */
  execStale() {
    const age = this.execAgeMs();
    return age === null || age > EXEC_STALE_MS;
  }

  nextBackoffMs() {
    const ms = RECONNECT_BACKOFF_MS[Math.min(this.attempt, RECONNECT_BACKOFF_MS.length - 1)];
    this.attempt += 1;
    return ms;
  }
}

/**
 * Transport state shown in the top bar:
 *   'connecting'   no event yet on the first stream
 *   'stream'       SSE alive
 *   'no_stream'    SSE down but /api/meta answers -> "未接入实时", all views stale
 *   'capacity'     server refused the stream (4 consoles open)
 *   'console_down' neither SSE nor /api/meta answers -> "控制台已断开"
 */
export function transportState({ streamAlive, metaOk, capacity, everConnected = true }) {
  if (streamAlive) return 'stream';
  if (capacity) return 'capacity';
  if (!everConnected && metaOk !== false) return 'connecting';
  return metaOk ? 'no_stream' : 'console_down';
}
