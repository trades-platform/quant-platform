// Priority-scheduled view fetcher (§4.4 #5):
// - At most MAX_IN_FLIGHT_GET (2) concurrent view GETs per page.
// - Priority order: P0 (runtime_info) > P1 (safety/session/preview) > P2 (other).
// - Coalesces duplicate queued keys.
// - Retries 503 E_VIEW_PENDING up to MAX_VIEW_PENDING_RETRIES (3) using Retry-After.
// - Aborts all in-flight reads before a write (abortAll).

import {
  classifyApiError,
  getView,
  MAX_VIEW_PENDING_RETRIES,
  viewPath,
  viewPriorityRank,
  type FetchLike,
} from '@/lib/api';
import type { RuntimeInfoData } from '@/types/wire';
import type { ClearTimerFn, SetTimerFn, TimerId } from './subscriptions';
import { ACCEPTED, DROP_FENCE, type ViewStore } from './viewStore';

export const MAX_IN_FLIGHT_GET = 2;

export interface ViewFetcherCallbacks {
  readonly isRetained: (key: string) => boolean;
  readonly onRuntimeInfo: (data: RuntimeInfoData) => void;
  readonly onActivityChange: (inFlightCount: number) => void;
  readonly onFatalHost: (message: string) => void;
}

export interface ViewFetcherOptions {
  readonly fetchImpl?: FetchLike | undefined;
  readonly setTimeoutImpl?: SetTimerFn | undefined;
  readonly clearTimeoutImpl?: ClearTimerFn | undefined;
}

export class ViewFetcher {
  private readonly store: ViewStore;
  private readonly cb: ViewFetcherCallbacks;
  private readonly fetchImpl: FetchLike;
  private readonly setTimer: SetTimerFn;
  private readonly clearTimer: ClearTimerFn;

  private readonly queue: string[] = [];
  private readonly inFlight = new Map<string, AbortController>();
  private readonly pendingRetries = new Map<string, number>();
  private readonly retryTimers = new Map<string, TimerId>();

  constructor(store: ViewStore, cb: ViewFetcherCallbacks, opts: ViewFetcherOptions = {}) {
    this.store = store;
    this.cb = cb;
    this.fetchImpl = opts.fetchImpl ?? fetch;
    this.setTimer = opts.setTimeoutImpl ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = opts.clearTimeoutImpl ?? ((id) => clearTimeout(id));
  }

  get inFlightCount(): number {
    return this.inFlight.size;
  }

  get queuedCount(): number {
    return this.queue.length;
  }

  enqueue(key: string): void {
    this.addToQueue(key);
    this.pump();
  }

  enqueueMany(keys: readonly string[]): void {
    for (const key of keys) this.addToQueue(key);
    this.pump();
  }

  private addToQueue(key: string): void {
    const existingTimer = this.retryTimers.get(key);
    if (existingTimer !== undefined) {
      this.clearTimer(existingTimer);
      this.retryTimers.delete(key);
    }
    if (this.inFlight.has(key) || this.queue.includes(key)) return;
    this.queue.push(key);
    this.queue.sort((a, b) => viewPriorityRank(a) - viewPriorityRank(b));
  }

  cancelKey(key: string): void {
    const idx = this.queue.indexOf(key);
    if (idx >= 0) this.queue.splice(idx, 1);
    const timer = this.retryTimers.get(key);
    if (timer !== undefined) {
      this.clearTimer(timer);
      this.retryTimers.delete(key);
    }
    this.pendingRetries.delete(key);
    const ctl = this.inFlight.get(key);
    if (ctl) {
      ctl.abort();
      this.inFlight.delete(key);
      this.cb.onActivityChange(this.inFlight.size);
    }
  }

  abortAll(): void {
    this.queue.length = 0;
    for (const timer of this.retryTimers.values()) this.clearTimer(timer);
    this.retryTimers.clear();
    this.pendingRetries.clear();
    for (const ctl of this.inFlight.values()) ctl.abort();
    const had = this.inFlight.size > 0;
    this.inFlight.clear();
    if (had) this.cb.onActivityChange(0);
  }

  private pump(): void {
    while (this.inFlight.size < MAX_IN_FLIGHT_GET && this.queue.length > 0) {
      const key = this.queue.shift();
      if (key === undefined) break;
      if (!this.cb.isRetained(key)) continue;
      void this.fetchOne(key);
    }
  }

  private async fetchOne(key: string): Promise<void> {
    const token = this.store.beginFetch(key);
    const ctl = new AbortController();
    this.inFlight.set(key, ctl);
    this.cb.onActivityChange(this.inFlight.size);

    let reenqueue = false;
    try {
      const reply = await getView(
        viewPath(key),
        { etag: token.etag, signal: ctl.signal },
        this.fetchImpl,
      );
      if (ctl.signal.aborted) return;

      if (reply.kind === 'ok') {
        this.pendingRetries.delete(key);
        const outcome = this.store.accept(token, reply.envelope, reply.etag);
        if (outcome === ACCEPTED && key === 'runtime_info' && reply.envelope.data) {
          this.cb.onRuntimeInfo(reply.envelope.data as RuntimeInfoData);
        } else if (outcome === DROP_FENCE && this.cb.isRetained(key)) {
          reenqueue = true;
        }
        return;
      }

      if (reply.kind === 'not-modified') {
        this.pendingRetries.delete(key);
        const outcome = this.store.acceptNotModified(token, reply.headers);
        if (outcome === DROP_FENCE && this.cb.isRetained(key)) {
          reenqueue = true;
        }
        return;
      }

      if (reply.kind === 'error') {
        const classified = classifyApiError(reply.status, reply.env, reply.retryAfter);
        if (classified.fatalStop) {
          this.cb.onFatalHost(classified.message);
          return;
        }
        if (classified.kind === 'VIEW_PENDING') {
          const attempts = this.pendingRetries.get(key) ?? 0;
          if (attempts < MAX_VIEW_PENDING_RETRIES && this.cb.isRetained(key)) {
            this.pendingRetries.set(key, attempts + 1);
            const delay = classified.retryAfterMs ?? 1000;
            const t = this.setTimer(() => {
              this.retryTimers.delete(key);
              if (this.cb.isRetained(key)) this.enqueue(key);
            }, delay);
            this.retryTimers.set(key, t);
            return;
          }
        }
        this.pendingRetries.delete(key);
        this.store.markFailed(key, classified.code ?? `HTTP_${reply.status}`);
        return;
      }

      if (!reply.aborted) {
        this.store.markFailed(key, 'NETWORK');
      }
    } finally {
      // cancelKey/abortAll may already have removed this controller and a newer
      // GET for the same key may own the slot; only release our own entry.
      if (this.inFlight.get(key) === ctl) {
        this.inFlight.delete(key);
        this.cb.onActivityChange(this.inFlight.size);
      }
      if (reenqueue && this.cb.isRetained(key)) {
        this.enqueue(key);
      } else {
        this.pump();
      }
    }
  }
}
