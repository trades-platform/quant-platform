// SSE watchdog (ARCH-FINAL §5.3). Clock source is injected for deterministic testing;
// in the browser it is performance.now(). Browser wall clock is never used for freshness.

import { isDecStr, toBig, type UsStr } from '@/lib/num';

export const STREAM_DEAD_MS = 20_000;
export const EXEC_STALE_MS = 5_000;
export const RECONNECT_BACKOFF_MS: readonly number[] = Object.freeze([1_000, 2_000, 5_000]);
export const CAPACITY_RETRY_MS = 30_000;
export const HIDDEN_CLOSE_MS = 30_000;

export type RawTransportState = 'connecting' | 'stream' | 'no_stream' | 'capacity' | 'console_down';
export type UiTransportKind = 'connecting' | 'stream' | 'dead' | 'capacity';

export class Watchdog {
  private readonly nowMono: () => number;
  private lastEventMono: number | null = null;
  private webNowUs: bigint | null = null;
  private webNowMono: number | null = null;
  private execFreshUs: bigint | null = null;
  private attempt = 0;

  constructor(nowMono: () => number = () => performance.now()) {
    this.nowMono = nowMono;
  }

  /** Feed any SSE event (name + validated payload). */
  feed(name: string, data: Readonly<Record<string, unknown>> | null | undefined): void {
    const now = this.nowMono();
    this.lastEventMono = now;
    if (data && isDecStr(data['web_now_us'])) {
      this.webNowUs = toBig(data['web_now_us']);
      this.webNowMono = now;
    }
    if (data && (name === 'fresh' || name === 'ping' || name === 'link')) {
      this.execFreshUs = isDecStr(data['exec_fresh_us']) ? toBig(data['exec_fresh_us']) : null;
    } else if (data && name === 'hello' && isDecStr(data['exec_fresh_us'])) {
      this.execFreshUs = toBig(data['exec_fresh_us']);
    }
    if (name === 'hello') this.attempt = 0;
  }

  /** Seed server/freshness timestamps from `/api/meta` when SSE has not delivered them yet. */
  seedFromMeta(serverUs: string | null | undefined, execFreshUs: string | null | undefined): void {
    if (this.webNowUs === null && isDecStr(serverUs)) {
      this.webNowUs = toBig(serverUs);
      this.webNowMono = this.nowMono();
    }
    if (this.execFreshUs === null && isDecStr(execFreshUs)) {
      this.execFreshUs = toBig(execFreshUs);
    }
  }

  /** Dead when no event yet, silent > 20 s, or monotonic clock moved backwards (fail closed). */
  streamDead(): boolean {
    if (this.lastEventMono === null) return true;
    const dt = this.nowMono() - this.lastEventMono;
    return dt < 0 || dt > STREAM_DEAD_MS;
  }

  reset(): void {
    this.lastEventMono = null;
    this.webNowUs = null;
    this.webNowMono = null;
    this.execFreshUs = null;
  }

  /** Estimated qp-web clock in microseconds (BigInt) or null before the first timed event. */
  estimatedWebNowUs(): bigint | null {
    if (this.webNowUs === null || this.webNowMono === null) return null;
    const elapsedMs = this.nowMono() - this.webNowMono;
    if (!(elapsedMs >= 0)) return null;
    return this.webNowUs + BigInt(Math.floor(elapsedMs * 1000));
  }

  /** Estimated qp-web clock as branded UsStr or null. */
  estimatedWebNowStr(): UsStr | null {
    const big = this.estimatedWebNowUs();
    return big === null ? null : (big.toString() as UsStr);
  }

  /** qp-exec freshness age in ms (Number) or null when unknown. */
  execAgeMs(): number | null {
    const now = this.estimatedWebNowUs();
    if (now === null || this.execFreshUs === null) return null;
    const d = (now - this.execFreshUs) / 1000n;
    if (d < 0n || d > BigInt(Number.MAX_SAFE_INTEGER)) return null;
    return Number(d);
  }

  /** All views render stale when qp-exec freshness is unknown or older than 5 s. */
  execStale(): boolean {
    const age = this.execAgeMs();
    return age === null || age > EXEC_STALE_MS;
  }

  nextBackoffMs(): number {
    const idx = Math.min(this.attempt, RECONNECT_BACKOFF_MS.length - 1);
    const ms = RECONNECT_BACKOFF_MS[idx] ?? 5_000;
    this.attempt += 1;
    return ms;
  }
}

export interface TransportInput {
  readonly streamAlive: boolean;
  readonly metaOk: boolean | null;
  readonly capacity: boolean;
  readonly everConnected?: boolean;
}

/**
 * Transport state projection:
 *   'connecting'   no event yet on the first stream
 *   'stream'       SSE alive
 *   'no_stream'    SSE down but /api/meta answers -> all views stale
 *   'capacity'     server refused the stream (4 consoles open)
 *   'console_down' neither SSE nor /api/meta answers
 */
export function transportState({
  streamAlive,
  metaOk,
  capacity,
  everConnected = true,
}: TransportInput): RawTransportState {
  if (streamAlive) return 'stream';
  if (capacity) return 'capacity';
  if (!everConnected && metaOk !== false) return 'connecting';
  return metaOk ? 'no_stream' : 'console_down';
}

export function toUiTransport(raw: RawTransportState): UiTransportKind {
  if (raw === 'stream' || raw === 'capacity' || raw === 'connecting') return raw;
  return 'dead';
}
