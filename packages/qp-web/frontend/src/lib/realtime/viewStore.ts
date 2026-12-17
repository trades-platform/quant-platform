// Per-key monotonic view store (ARCH-FINAL §5.2, WEB-V2-SKELETON-FINAL §4.4).
// - Per-key listener buckets for useSyncExternalStore.
// - Unchanged slots return the exact same Object.freeze() snapshot reference.
// - P0/P1 changes notify immediately; P2 changes can be batched with requestAnimationFrame.

import { isSubscribable, viewPriorityRank, type NotModifiedHeaders } from '@/lib/api';
import { cmpDec, isDecStr, type VerStr } from '@/lib/num';
import type { HelloEvent, StaleEvent, UpdEvent, ViewEnvelope, ViewMeta } from '@/types/wire';
import type { LegacyViewState } from './liveness';

export const ACCEPTED = 'accepted' as const;
export const DROP_INSTANCE = 'dropped:instance' as const;
export const DROP_FENCE = 'dropped:fence' as const;
export const DROP_VER = 'dropped:ver' as const;
export const DROP_MALFORMED = 'dropped:malformed' as const;

export type AcceptOutcome =
  | typeof ACCEPTED
  | typeof DROP_INSTANCE
  | typeof DROP_FENCE
  | typeof DROP_VER
  | typeof DROP_MALFORMED;

export type ViewSlotStatus = 'loading' | 'ready' | 'stale' | 'subs-clipped' | 'error';
export type SubscriptionState = 'pending' | 'accepted' | 'clipped' | 'not-subscribable';

export interface ViewSlot<T = unknown> {
  readonly key: string;
  readonly status: ViewSlotStatus;
  readonly data: T | undefined;
  readonly meta: ViewMeta | null;
  readonly ver: VerStr | null;
  readonly stale: boolean;
  readonly staleReason: string | null;
  readonly errorCode: string | null;
  readonly fence: number;
  readonly etag: string | null;
  readonly subscription: SubscriptionState;
  readonly accepted: boolean;
}

export interface FetchToken {
  readonly key: string;
  readonly fence: number;
  readonly etag: string | null;
}

export interface LegacyViewProjection<T = unknown> {
  readonly state: LegacyViewState;
  readonly data: T | undefined;
  readonly meta: ViewMeta | null;
}

interface InternalSlot {
  key: string;
  rawStatus: 'empty' | 'loading' | 'refreshing' | 'ready' | 'error';
  data: unknown;
  meta: ViewMeta | null;
  ver: VerStr | null;
  stale: boolean;
  staleReason: string | null;
  errorCode: string | null;
  fence: number;
  etag: string | null;
  subs: number;
  unconditional: boolean;
  subscription: SubscriptionState;
  snap: ViewSlot;
}

export type RafScheduler = (cb: () => void) => void;

function buildSnap(s: InternalSlot, globalLive: boolean): ViewSlot {
  const isClipped = s.subscription === 'clipped';
  const subPending = s.subscription === 'pending';
  const effectiveStale = s.stale || !globalLive || isClipped || subPending;

  let status: ViewSlotStatus;
  if (s.meta === null) {
    status = s.rawStatus === 'error' ? 'error' : 'loading';
  } else if (isClipped) {
    status = 'subs-clipped';
  } else if (effectiveStale) {
    status = 'stale';
  } else {
    status = 'ready';
  }

  let staleReason: string | null = null;
  if (s.stale) staleReason = s.staleReason;
  else if (isClipped) staleReason = 'SUBS_CLIPPED';
  else if (subPending) staleReason = 'SUBS_PENDING';
  else if (!globalLive) staleReason = 'EXEC_LINK';

  return Object.freeze({
    key: s.key,
    status,
    data: s.data,
    meta: s.meta,
    ver: s.ver,
    stale: effectiveStale,
    staleReason,
    errorCode: s.errorCode,
    fence: s.fence,
    etag: s.etag,
    subscription: s.subscription,
    accepted: s.subscription === 'accepted',
  });
}

function sameSnap(a: ViewSlot, b: ViewSlot): boolean {
  return (
    a.status === b.status &&
    a.data === b.data &&
    a.meta === b.meta &&
    a.ver === b.ver &&
    a.stale === b.stale &&
    a.staleReason === b.staleReason &&
    a.errorCode === b.errorCode &&
    a.fence === b.fence &&
    a.etag === b.etag &&
    a.subscription === b.subscription &&
    a.accepted === b.accepted
  );
}

export class ViewStore {
  instance: HelloEvent | null = null;
  pageBuildId: string | null = null;
  pageWebInstance: string | null = null;
  writesLocked = false;

  private readonly slots = new Map<string, InternalSlot>();
  private readonly keyListeners = new Map<string, Set<() => void>>();
  private readonly globalListeners = new Set<() => void>();
  private readonly pendingRafKeys = new Set<string>();
  private rafScheduled = false;
  private globalLive = true;
  private readonly scheduleRaf: RafScheduler | null;

  constructor(opts: { scheduleRaf?: RafScheduler | null } = {}) {
    this.scheduleRaf = opts.scheduleRaf ?? null;
  }

  /** Per-key subscription for useSyncExternalStore. */
  subscribe = (key: string, cb: () => void): (() => void) => {
    this.ensureSlot(key);
    let set = this.keyListeners.get(key);
    if (!set) {
      set = new Set();
      this.keyListeners.set(key, set);
    }
    set.add(cb);
    return () => {
      set?.delete(cb);
      if (set && set.size === 0) this.keyListeners.delete(key);
    };
  };

  /** Optional global listener (for internal engine coordination / tests). */
  subscribeAll(cb: () => void): () => void {
    this.globalListeners.add(cb);
    return () => this.globalListeners.delete(cb);
  }

  getSnapshot = <T = unknown>(key: string): ViewSlot<T> => {
    return this.ensureSlot(key).snap as ViewSlot<T>;
  };

  private ensureSlot(key: string): InternalSlot {
    let s = this.slots.get(key);
    if (s === undefined) {
      const subState: SubscriptionState = isSubscribable(key) ? 'pending' : 'not-subscribable';
      s = {
        key,
        rawStatus: 'empty',
        data: undefined,
        meta: null,
        ver: null,
        stale: true,
        staleReason: null,
        errorCode: null,
        fence: 0,
        etag: null,
        subs: 0,
        unconditional: true,
        subscription: subState,
        snap: Object.freeze({
          key,
          status: 'loading',
          data: undefined,
          meta: null,
          ver: null,
          stale: true,
          staleReason: null,
          errorCode: null,
          fence: 0,
          etag: null,
          subscription: subState,
          accepted: false,
        }),
      };
      s.snap = buildSnap(s, this.globalLive);
      this.slots.set(key, s);
    }
    return s;
  }

  private refreshAndNotify(key: string, immediate = false): void {
    const s = this.slots.get(key);
    if (s === undefined) return;
    const next = buildSnap(s, this.globalLive);
    if (sameSnap(s.snap, next)) return;
    s.snap = next;

    const isHighPriority = immediate || viewPriorityRank(key) <= 1 || this.scheduleRaf === null;
    if (isHighPriority) {
      this.emitKey(key);
      for (const fn of this.globalListeners) fn();
      return;
    }

    this.pendingRafKeys.add(key);
    if (!this.rafScheduled) {
      this.rafScheduled = true;
      this.scheduleRaf(() => {
        this.rafScheduled = false;
        const batch = [...this.pendingRafKeys];
        this.pendingRafKeys.clear();
        for (const k of batch) this.emitKey(k);
        if (batch.length > 0) {
          for (const fn of this.globalListeners) fn();
        }
      });
    }
  }

  private emitKey(key: string): void {
    const set = this.keyListeners.get(key);
    if (!set) return;
    for (const fn of set) fn();
  }

  /** Update page-wide liveness flag; notifies ONLY slots whose snapshot changes. */
  setGlobalLive(live: boolean): void {
    if (this.globalLive === live) return;
    this.globalLive = live;
    for (const key of this.slots.keys()) {
      this.refreshAndNotify(key, true);
    }
  }

  /** Update subscription state ('pending' | 'accepted' | 'clipped' | 'not-subscribable') for a key. */
  setSubscriptionState(key: string, state: SubscriptionState): void {
    const s = this.ensureSlot(key);
    const normalized: SubscriptionState = isSubscribable(key) ? state : 'not-subscribable';
    if (s.subscription === normalized) return;
    s.subscription = normalized;
    this.refreshAndNotify(key, true);
  }

  /** Page-local fence bump: the next GET for these keys must bypass If-None-Match. */
  bumpFence(keys: readonly string[] | null = null): void {
    const targets = keys === null ? [...this.slots.keys()] : keys;
    for (const k of targets) {
      const s = this.ensureSlot(k);
      s.fence += 1;
      s.unconditional = true;
      this.refreshAndNotify(k, true);
    }
  }

  /**
   * Apply SSE `hello`. A new web_instance/build_id vs page load locks writes.
   * Any (web_instance, cache_epoch) change invalidates every slot and restarts ver ordering.
   */
  onHello(hello: HelloEvent): { readonly epochChanged: boolean; readonly writesLocked: boolean } {
    if (this.pageBuildId === null) {
      this.pageBuildId = hello.build_id;
      this.pageWebInstance = hello.web_instance;
    } else if (hello.build_id !== this.pageBuildId || hello.web_instance !== this.pageWebInstance) {
      this.writesLocked = true;
    }
    const prev = this.instance;
    this.instance = { ...hello };
    const epochChanged =
      prev === null || prev.web_instance !== hello.web_instance || prev.cache_epoch !== hello.cache_epoch;
    if (epochChanged) {
      for (const s of this.slots.values()) {
        s.stale = true;
        s.staleReason = 'EXEC_LINK';
        s.etag = null;
        s.ver = null;
      }
    }
    this.bumpFence();
    return { epochChanged, writesLocked: this.writesLocked };
  }

  /** `stale{keys}` / `stale{all:true}` mark stale immediately, before any GET. */
  onStale(evt: StaleEvent): void {
    const targets = evt.all === true ? [...this.slots.keys()] : [...(evt.keys ?? [])];
    for (const k of targets) {
      const s = this.ensureSlot(k);
      s.stale = true;
      s.staleReason = 'LAGGING';
    }
    this.bumpFence(targets);
  }

  /** `upd{key, ver, cache_epoch}`: returns true when the key should be re-fetched. */
  onUpd(evt: Partial<UpdEvent> & { readonly key: string }): boolean {
    if (this.instance === null || evt.cache_epoch !== this.instance.cache_epoch) return false;
    const s = this.slots.get(evt.key);
    if (s === undefined || s.subs === 0) return false;
    if (!isDecStr(evt.ver)) return false;
    return s.ver === null || cmpDec(evt.ver, s.ver) > 0 || s.stale;
  }

  /** Capture a fetch token when a GET starts; first GET after a fence bump omits If-None-Match. */
  beginFetch(key: string): FetchToken {
    const s = this.ensureSlot(key);
    const token: FetchToken = { key, fence: s.fence, etag: s.unconditional ? null : s.etag };
    s.rawStatus = s.rawStatus === 'ready' ? 'refreshing' : 'loading';
    return token;
  }

  /** Accept a 200 view envelope `{meta, data}` under §4.4 / §5.2 monotonic rules. */
  accept(token: FetchToken, envelope: Partial<ViewEnvelope> | null | undefined, etag: string | null = null): AcceptOutcome {
    const s = this.ensureSlot(token.key);
    const meta = envelope?.meta;
    if (
      meta === null ||
      meta === undefined ||
      typeof meta !== 'object' ||
      !isDecStr(meta.ver) ||
      typeof meta.stale !== 'boolean'
    ) {
      return DROP_MALFORMED;
    }
    const inst = this.instance;
    if (inst === null || meta.web_instance !== inst.web_instance || meta.cache_epoch !== inst.cache_epoch) {
      return DROP_INSTANCE;
    }
    if (token.fence < s.fence) return DROP_FENCE;
    if (s.ver !== null && cmpDec(meta.ver, s.ver) < 0) return DROP_VER;
    s.data = envelope?.data;
    s.meta = meta;
    s.ver = meta.ver;
    s.stale = meta.stale;
    s.staleReason = meta.stale ? (meta.stale_reason ?? null) : null;
    s.errorCode = null;
    s.etag = etag;
    s.unconditional = false;
    s.rawStatus = 'ready';
    this.refreshAndNotify(token.key);
    return ACCEPTED;
  }

  /** Accept a 304 Not Modified reply only for current fence, same epoch, and same ver. */
  acceptNotModified(token: FetchToken, headers: NotModifiedHeaders): AcceptOutcome {
    const s = this.ensureSlot(token.key);
    if (token.etag === null || token.fence < s.fence || s.ver === null) return DROP_FENCE;
    const inst = this.instance;
    if (inst === null || headers.cacheEpoch !== inst.cache_epoch) return DROP_INSTANCE;
    if (headers.ver !== s.ver) return DROP_VER;
    if (headers.stale !== true && headers.stale !== false) return DROP_MALFORMED;
    s.stale = headers.stale;
    s.staleReason = headers.stale ? (s.staleReason ?? 'LAGGING') : null;
    s.errorCode = null;
    s.rawStatus = 'ready';
    this.refreshAndNotify(token.key);
    return ACCEPTED;
  }

  /** Mark one key failed without touching other keys. */
  markFailed(key: string, errorCode: string | null = null): void {
    const s = this.ensureSlot(key);
    s.stale = true;
    s.errorCode = errorCode;
    s.rawStatus = s.meta === null ? 'error' : 'ready';
    this.refreshAndNotify(key, true);
  }

  addSub(key: string): number {
    const s = this.ensureSlot(key);
    s.subs += 1;
    return s.subs;
  }

  removeSub(key: string): number {
    const s = this.slots.get(key);
    if (s === undefined) return 0;
    if (s.subs > 0) s.subs -= 1;
    return s.subs;
  }

  subCount(key: string): number {
    return this.slots.get(key)?.subs ?? 0;
  }

  subscribedKeys(): string[] {
    return [...this.slots.entries()]
      .filter(([, s]) => s.subs > 0)
      .map(([k]) => k)
      .sort();
  }

  /** Legacy-compatible projection for safetyViewsNotReady / deployExpect. */
  view<T = unknown>(key: string, globalLive = true): LegacyViewProjection<T> {
    const s = this.slots.get(key);
    if (s === undefined || s.meta === null) {
      return { state: s?.rawStatus === 'error' ? 'ERROR' : 'NOT_LOADED', data: undefined, meta: null };
    }
    return {
      state: s.stale || !globalLive ? 'STALE' : 'LIVE',
      data: s.data as T,
      meta: s.meta,
    };
  }
}
