// Debounced subscription set manager (§4.4 #4).
// - Collects retained subscribable keys, debounces 50ms, POSTs /api/subscriptions.
// - Handles E_SUB_REV (bump rev + resend), E_SUB_LIMIT (priority clip + mark 'clipped'),
//   E_NO_CLIENT (wait for next hello).
// - Automatically restores previously clipped keys when retained keys drop.

import { isSubscribable, postJson, viewPriorityRank, type FetchLike } from '@/lib/api';
import { incDec, type VerStr } from '@/lib/num';
import type { SubscriptionState } from './viewStore';

export const SUB_DEBOUNCE_MS = 50;
const MAX_REV_RETRIES = 3;
/** Backoff for answers that carry no actionable code (network failure, 5xx, unparseable): retry, never stick. */
export const SUB_RETRY_DELAYS_MS: readonly number[] = Object.freeze([1_000, 2_000, 5_000, 10_000, 30_000]);

export interface SubscriptionCallbacks {
  readonly onKeyState: (key: string, state: SubscriptionState) => void;
  readonly onAcceptedChange: (accepted: boolean, rev: VerStr | null) => void;
  readonly onActivityChange: (inFlight: boolean) => void;
  readonly onFatalHost: (message: string) => void;
}

export type TimerId = ReturnType<typeof setTimeout>;
export type SetTimerFn = (fn: () => void, ms: number) => TimerId;
export type ClearTimerFn = (id: TimerId) => void;

export interface SubscriptionManagerOptions {
  readonly fetchImpl?: FetchLike | undefined;
  readonly debounceMs?: number | undefined;
  readonly setTimeoutImpl?: SetTimerFn | undefined;
  readonly clearTimeoutImpl?: ClearTimerFn | undefined;
}

function sortByPriority(keys: readonly string[]): string[] {
  return [...keys].sort((a, b) => {
    const diff = viewPriorityRank(a) - viewPriorityRank(b);
    return diff !== 0 ? diff : a < b ? -1 : a > b ? 1 : 0;
  });
}

function sameList(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export class SubscriptionManager {
  private readonly cb: SubscriptionCallbacks;
  private readonly fetchImpl: FetchLike;
  private readonly debounceMs: number;
  private readonly setTimer: SetTimerFn;
  private readonly clearTimer: ClearTimerFn;

  private clientId: string | null = null;
  private rev: VerStr = '0' as VerStr;
  private acceptedRev: VerStr | null = null;
  private accepted = false;
  private desired: string[] = [];
  private acceptedKeys = new Set<string>();
  private clippedKeys = new Set<string>();
  private clipLimit: number | null = null;

  private timer: TimerId | null = null;
  private inFlightFlag = false;
  private dirty = false;
  private revRetries = 0;
  private failRetries = 0;
  private stopped = false;

  constructor(cb: SubscriptionCallbacks, opts: SubscriptionManagerOptions = {}) {
    this.cb = cb;
    this.fetchImpl = opts.fetchImpl ?? fetch;
    this.debounceMs = opts.debounceMs ?? SUB_DEBOUNCE_MS;
    this.setTimer = opts.setTimeoutImpl ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = opts.clearTimeoutImpl ?? ((id) => clearTimeout(id));
  }

  get inFlight(): boolean {
    return this.inFlightFlag;
  }

  get isAccepted(): boolean {
    return this.accepted;
  }

  get lastAcceptedRev(): VerStr | null {
    return this.acceptedRev;
  }

  /** Reset client session on SSE hello; clears previous clip limit and schedules resubscribe. */
  onHello(clientId: string): void {
    this.stopped = false;
    this.clientId = clientId;
    this.accepted = false;
    this.acceptedRev = null;
    this.acceptedKeys.clear();
    this.clippedKeys.clear();
    this.clipLimit = null;
    this.revRetries = 0;
    this.failRetries = 0;
    for (const k of this.desired) {
      this.cb.onKeyState(k, 'pending');
    }
    this.cb.onAcceptedChange(false, null);
    this.schedule(0);
  }

  /** Update desired retained keys (may contain non-subscribable keys, which are marked directly). */
  setRetainedKeys(allKeys: readonly string[]): void {
    const nextSubscribable: string[] = [];
    for (const k of allKeys) {
      if (isSubscribable(k)) {
        nextSubscribable.push(k);
      } else {
        this.cb.onKeyState(k, 'not-subscribable');
      }
    }
    const sorted = sortByPriority(nextSubscribable);
    if (sameList(sorted, this.desired)) return;

    const shrank = sorted.length < this.desired.length;
    this.desired = sorted;
    // When slots are freed (or a new desired set arrives), lift clipLimit so previously clipped keys can recover.
    if (shrank || (this.clipLimit !== null && sorted.length <= this.clipLimit)) {
      this.clipLimit = null;
    }
    for (const k of sorted) {
      if (!this.acceptedKeys.has(k) && !this.clippedKeys.has(k)) {
        this.cb.onKeyState(k, 'pending');
      }
    }
    if (this.clientId !== null) {
      this.schedule(this.debounceMs);
    }
  }

  stop(): void {
    this.stopped = true;
    this.clientId = null;
    if (this.timer !== null) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
  }

  private schedule(delayMs: number): void {
    if (this.stopped || this.clientId === null) return;
    if (this.inFlightFlag) {
      this.dirty = true;
      return;
    }
    if (this.timer !== null) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
    this.timer = this.setTimer(() => {
      this.timer = null;
      void this.flush();
    }, delayMs);
  }

  private async flush(): Promise<void> {
    if (this.stopped || this.clientId === null || this.inFlightFlag) return;
    const cid = this.clientId;
    const limit = this.clipLimit === null ? this.desired.length : Math.min(this.clipLimit, this.desired.length);
    const toSend = this.desired.slice(0, limit);
    const clipped = this.desired.slice(limit);

    this.rev = incDec(this.rev) as VerStr;
    const sentRev = this.rev;

    this.inFlightFlag = true;
    this.dirty = false;
    this.cb.onActivityChange(true);

    let resendImmediate = false;
    let retryDelayMs: number | null = null;
    try {
      const res = await postJson(
        '/api/subscriptions',
        { client_id: cid, rev: sentRev, keys: toSend },
        undefined,
        this.fetchImpl,
      );
      if (this.stopped || this.clientId !== cid) return;

      if (res.http === 421) {
        this.cb.onFatalHost('请通过本机回环地址 http://127.0.0.1:<port>/ 访问控制台。');
        return;
      }

      if (res.http === 200) {
        this.revRetries = 0;
        this.failRetries = 0;
        this.accepted = true;
        this.acceptedRev = sentRev;
        this.acceptedKeys = new Set(toSend);
        this.clippedKeys = new Set(clipped);
        for (const k of toSend) this.cb.onKeyState(k, 'accepted');
        for (const k of clipped) this.cb.onKeyState(k, 'clipped');
        this.cb.onAcceptedChange(true, sentRev);
        return;
      }

      const code = res.env && 'code' in res.env && typeof res.env.code === 'string' ? res.env.code : null;
      if (code === 'E_SUB_REV' && this.revRetries < MAX_REV_RETRIES) {
        this.revRetries += 1;
        resendImmediate = true;
        return;
      }

      if (code === 'E_SUB_LIMIT') {
        if (toSend.length > 0) {
          const nextLimit = toSend.length - 1;
          this.clipLimit = nextLimit;
          for (const k of this.desired.slice(nextLimit)) {
            this.acceptedKeys.delete(k);
            this.clippedKeys.add(k);
            this.cb.onKeyState(k, 'clipped');
          }
          if (nextLimit > 0) {
            resendImmediate = true;
          } else {
            this.accepted = false;
            this.cb.onAcceptedChange(false, this.acceptedRev);
          }
        }
        return;
      }

      if (code === 'E_NO_CLIENT') {
        this.clientId = null;
        this.accepted = false;
        this.acceptedRev = null;
        this.acceptedKeys.clear();
        this.cb.onAcceptedChange(false, null);
        return;
      }

      // No actionable code (network failure, 5xx, unparseable, rev retries exhausted): not accepted for now, but
      // retry with a bounded backoff instead of waiting for the next hello.
      this.accepted = false;
      this.cb.onAcceptedChange(false, this.acceptedRev);
      this.revRetries = 0;
      retryDelayMs = SUB_RETRY_DELAYS_MS[Math.min(this.failRetries, SUB_RETRY_DELAYS_MS.length - 1)] ?? 30_000;
      this.failRetries += 1;
    } finally {
      this.inFlightFlag = false;
      this.cb.onActivityChange(false);
      if (!this.stopped && this.clientId !== null) {
        if (resendImmediate) {
          void this.flush();
        } else if (this.dirty) {
          this.dirty = false;
          this.schedule(this.debounceMs);
        } else if (retryDelayMs !== null) {
          this.schedule(retryDelayMs);
        }
      }
    }
  }
}
