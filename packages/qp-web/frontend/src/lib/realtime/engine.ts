// RealtimeEngine (§4.4): coordinates SSE stream, ViewStore, LinkStore, ClockStore,
// Watchdog, SubscriptionManager, ViewFetcher, visibility-triggered close/resume,
// and DOM readiness/settled markers (`data-qp-ready`, `data-qp-transport`, `data-qp-settled`).

import { classifyApiError, getJson, validateMeta, type FetchLike } from '@/lib/api';
import type { VerStr } from '@/lib/num';
import type {
  ExecLifecycleState,
  ExecLinkState,
  HelloEvent,
  JobEvent,
  LinkEvent,
  MetaDoc,
  RuntimeInfoData,
  SseEventMap,
  SseEventName,
} from '@/types/wire';
import { ClockStore, type ClockSnap } from './clockStore';
import { ViewFetcher } from './fetcher';
import { LinkStore, type LinkSnap } from './linkStore';
import { liveness } from './liveness';
import { SseConnection, type EventSourceFactory } from './sse';
import { SubscriptionManager, type ClearTimerFn, type SetTimerFn, type TimerId } from './subscriptions';
import { ViewStore, type RafScheduler, type ViewSlot } from './viewStore';
import {
  CAPACITY_RETRY_MS,
  HIDDEN_CLOSE_MS,
  STREAM_DEAD_MS,
  toUiTransport,
  transportState,
  Watchdog,
  type RawTransportState,
} from './watchdog';

const SETTLED_QUIET_MS = 500;
const INITIAL_ERROR_READY_THRESHOLD = 3;
const LINK_STATES: ReadonlySet<string> = new Set<ExecLinkState>([
  'connecting',
  'live',
  'unresponsive',
  'lost',
  'stopped_clean',
  'not_running',
]);

export type IntervalId = ReturnType<typeof setInterval>;
export type SetIntervalFn = (fn: () => void, ms: number) => IntervalId;
export type ClearIntervalFn = (id: IntervalId) => void;

export interface RealtimeEngineOptions {
  readonly fetchImpl?: FetchLike | undefined;
  readonly eventSourceFactory?: EventSourceFactory | undefined;
  readonly nowMono?: (() => number) | undefined;
  readonly documentRef?: Document | null | undefined;
  readonly scheduleRaf?: RafScheduler | null | undefined;
  readonly subDebounceMs?: number | undefined;
  readonly settledQuietMs?: number | undefined;
  readonly setTimeoutImpl?: SetTimerFn | undefined;
  readonly clearTimeoutImpl?: ClearTimerFn | undefined;
  readonly setIntervalImpl?: SetIntervalFn | undefined;
  readonly clearIntervalImpl?: ClearIntervalFn | undefined;
}

export class RealtimeEngine {
  readonly views: ViewStore;
  readonly link: LinkStore;
  readonly clock: ClockStore;

  private readonly watchdog: Watchdog;
  private readonly sse: SseConnection;
  private readonly subs: SubscriptionManager;
  private readonly fetcher: ViewFetcher;
  private readonly fetchImpl: FetchLike;
  private readonly nowMono: () => number;
  private readonly doc: Document | null;
  private readonly settledQuietMs: number;
  private readonly setTimer: SetTimerFn;
  private readonly clearTimer: ClearTimerFn;
  private readonly setTick: SetIntervalFn;
  private readonly clearTick: ClearIntervalFn;

  private readonly jobListeners = new Set<(evt: JobEvent) => void>();

  private meta: MetaDoc | null = null;
  private metaOk: boolean | null = null;
  private metaDone = false;
  /** Order guard for concurrent /api/meta polls: only a reply newer than the last applied one may apply. */
  private metaIssuedSeq = 0;
  private metaAppliedSeq = 0;
  /** Bumped per SSE `link` event; a meta reply requested before the latest link event is older than it. */
  private linkEventSeq = 0;
  private hello: HelloEvent | null = null;
  private lifecycle: ExecLifecycleState | null = null;
  private fatalHostError: string | null = null;

  private gotHello = false;
  private gotCapacity = false;
  private everConnected = false;
  private initialConnectErrors = 0;
  private capacityActive = false;
  private started = false;
  private hiddenClosed = false;
  private sseOpenedMono: number | null = null;
  private gotEventOnCurrentStream = false;

  private tickHandle: IntervalId | null = null;
  private reconnectHandle: TimerId | null = null;
  private hiddenHandle: TimerId | null = null;
  private settledHandle: TimerId | null = null;
  private visibilityListener: (() => void) | null = null;

  constructor(opts: RealtimeEngineOptions = {}) {
    this.fetchImpl = opts.fetchImpl ?? fetch;
    this.nowMono = opts.nowMono ?? (() => performance.now());
    this.doc = opts.documentRef !== undefined ? opts.documentRef : (globalThis.document ?? null);
    this.settledQuietMs = opts.settledQuietMs ?? SETTLED_QUIET_MS;
    this.setTimer = opts.setTimeoutImpl ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = opts.clearTimeoutImpl ?? ((id) => clearTimeout(id));
    this.setTick = opts.setIntervalImpl ?? ((fn, ms) => setInterval(fn, ms));
    this.clearTick = opts.clearIntervalImpl ?? ((id) => clearInterval(id));

    const defaultRaf: RafScheduler | null =
      opts.scheduleRaf !== undefined
        ? opts.scheduleRaf
        : typeof globalThis.requestAnimationFrame === 'function'
          ? (cb) => {
              globalThis.requestAnimationFrame(() => cb());
            }
          : null;

    this.views = new ViewStore({ scheduleRaf: defaultRaf });
    this.link = new LinkStore();
    this.clock = new ClockStore();
    this.watchdog = new Watchdog(opts.nowMono);

    this.subs = new SubscriptionManager(
      {
        onKeyState: (key, state) => this.views.setSubscriptionState(key, state),
        onAcceptedChange: () => {
          this.syncProjections();
        },
        onActivityChange: () => {
          this.updateSettledState();
        },
        onFatalHost: (msg) => this.handleFatalHost(msg),
      },
      {
        fetchImpl: this.fetchImpl,
        debounceMs: opts.subDebounceMs,
        setTimeoutImpl: this.setTimer,
        clearTimeoutImpl: this.clearTimer,
      },
    );

    this.fetcher = new ViewFetcher(
      this.views,
      {
        isRetained: (key) => this.views.subCount(key) > 0,
        onRuntimeInfo: (data) => this.onRuntimeInfo(data),
        onActivityChange: () => this.updateSettledState(),
        onFatalHost: (msg) => this.handleFatalHost(msg),
      },
      {
        fetchImpl: this.fetchImpl,
        setTimeoutImpl: this.setTimer,
        clearTimeoutImpl: this.clearTimer,
      },
    );

    this.sse = new SseConnection(
      {
        onEvent: (name, data) => this.onSseEvent(name, data),
        onError: () => this.onSseError(),
      },
      opts.eventSourceFactory ? { factory: opts.eventSourceFactory } : {},
    );
  }

  // Bound convenience accessors for React hooks
  subscribeView = (key: string, cb: () => void): (() => void) => this.views.subscribe(key, cb);
  getViewSnapshot = <T = unknown>(key: string): ViewSlot<T> => this.views.getSnapshot<T>(key);
  subscribeLink = (cb: () => void): (() => void) => this.link.subscribe(cb);
  getLinkSnapshot = (): LinkSnap => this.link.getSnapshot();
  subscribeClock = (cb: () => void): (() => void) => this.clock.subscribe(cb);
  getClockSnapshot = (): ClockSnap => this.clock.getSnapshot();

  subscribeJobs(cb: (evt: JobEvent) => void): () => void {
    this.jobListeners.add(cb);
    return () => this.jobListeners.delete(cb);
  }

  start(): void {
    if (this.started) return;
    this.started = true;
    void this.pollMeta();
    this.openSse();
    this.tickHandle = this.setTick(() => this.onTick(), 1000);
    if (this.doc && typeof this.doc.addEventListener === 'function') {
      this.visibilityListener = () => this.onVisibilityChange();
      this.doc.addEventListener('visibilitychange', this.visibilityListener);
    }
  }

  private openSse(): void {
    this.sseOpenedMono = this.nowMono();
    this.gotEventOnCurrentStream = false;
    this.sse.open();
  }

  private closeSse(): void {
    this.sseOpenedMono = null;
    this.gotEventOnCurrentStream = false;
    this.sse.close();
  }

  stop(): void {
    this.started = false;
    if (this.tickHandle !== null) {
      this.clearTick(this.tickHandle);
      this.tickHandle = null;
    }
    if (this.reconnectHandle !== null) {
      this.clearTimer(this.reconnectHandle);
      this.reconnectHandle = null;
    }
    if (this.hiddenHandle !== null) {
      this.clearTimer(this.hiddenHandle);
      this.hiddenHandle = null;
    }
    if (this.settledHandle !== null) {
      this.clearTimer(this.settledHandle);
      this.settledHandle = null;
    }
    if (this.doc && this.visibilityListener && typeof this.doc.removeEventListener === 'function') {
      this.doc.removeEventListener('visibilitychange', this.visibilityListener);
      this.visibilityListener = null;
    }
    this.sse.close();
    this.subs.stop();
    this.fetcher.abortAll();
  }

  retain(key: string): () => void {
    const count = this.views.addSub(key);
    if (count === 1) {
      this.subs.setRetainedKeys(this.views.subscribedKeys());
      if (this.hello !== null) {
        this.fetcher.enqueue(key);
      }
    }
    return () => {
      const next = this.views.removeSub(key);
      if (next === 0) {
        this.fetcher.cancelKey(key);
        this.subs.setRetainedKeys(this.views.subscribedKeys());
      }
    };
  }

  refetch(keys?: readonly string[]): void {
    const targets = keys ?? this.views.subscribedKeys();
    this.views.bumpFence(targets);
    this.fetcher.enqueueMany(targets.filter((k) => this.views.subCount(k) > 0));
  }

  abortInFlightViews(): void {
    this.fetcher.abortAll();
  }

  async pollMeta(): Promise<void> {
    this.metaIssuedSeq += 1;
    const seq = this.metaIssuedSeq;
    const linkAtIssue = this.linkEventSeq;
    const res = await getJson<unknown>('/api/meta', undefined, this.fetchImpl);
    if (!this.started) return;
    if (res.http === 421) {
      this.metaDone = true;
      this.metaOk = false;
      this.handleFatalHost(classifyApiError(421, null).message);
      return;
    }
    // A slower reply to an older poll (or one requested before the latest link event) must not overwrite newer state.
    if (seq <= this.metaAppliedSeq || linkAtIssue !== this.linkEventSeq) return;
    this.metaAppliedSeq = seq;
    this.metaDone = true;
    const valid = res.http === 200 ? validateMeta(res.body) : null;
    if (valid !== null) {
      this.meta = valid;
      this.metaOk = true;
      this.watchdog.seedFromMeta(valid.web.server_us, valid.exec.exec_fresh_us);
    } else {
      this.metaOk = false;
    }
    this.syncProjections();
    this.syncDomReady();
  }

  private onSseEvent<K extends SseEventName>(name: K, data: SseEventMap[K]): void {
    if (!this.started || this.fatalHostError !== null) return;
    this.gotEventOnCurrentStream = true;
    this.watchdog.feed(name, data as unknown as Readonly<Record<string, unknown>>);

    if (name === 'hello') {
      const hello = data as HelloEvent;
      this.gotHello = true;
      this.everConnected = true;
      this.capacityActive = false;
      this.initialConnectErrors = 0;
      this.hello = hello;
      this.views.onHello(hello);
      this.subs.onHello(hello.client_id);
      this.subs.setRetainedKeys(this.views.subscribedKeys());
      this.fetcher.enqueueMany(this.views.subscribedKeys());
      this.syncProjections();
      this.syncDomReady();
      return;
    }

    if (name === 'capacity') {
      this.gotCapacity = true;
      this.capacityActive = true;
      this.closeSse();
      this.watchdog.reset();
      this.scheduleReconnect(CAPACITY_RETRY_MS);
      this.syncProjections();
      this.syncDomReady();
      return;
    }

    if (name === 'upd') {
      const upd = data as SseEventMap['upd'];
      this.markUnsettled();
      if (this.views.onUpd(upd)) {
        this.fetcher.enqueue(upd.key);
      }
      this.updateSettledState();
      return;
    }

    if (name === 'stale') {
      const st = data as SseEventMap['stale'];
      this.views.onStale(st);
      const targets = st.all === true ? this.views.subscribedKeys() : (st.keys ?? []);
      this.fetcher.enqueueMany(targets.filter((k) => this.views.subCount(k) > 0));
      return;
    }

    if (name === 'link') {
      this.linkEventSeq += 1;
      this.applyLinkEvent(data as LinkEvent);
      void this.pollMeta();
      this.syncProjections();
      return;
    }

    if (name === 'job') {
      const job = data as JobEvent;
      for (const fn of this.jobListeners) fn(job);
      return;
    }

    if (name === 'fresh' || name === 'ping') {
      this.syncClock();
      this.syncProjections();
    }
  }

  private onSseError(): void {
    if (!this.started || this.fatalHostError !== null) return;
    if (this.capacityActive) return;
    this.closeSse();
    if (!this.gotHello && !this.gotCapacity) {
      this.initialConnectErrors += 1;
    }
    this.watchdog.reset();
    this.syncProjections();
    this.syncDomReady();
    this.scheduleReconnect(this.watchdog.nextBackoffMs());
  }

  private onTick(): void {
    if (!this.started || this.fatalHostError !== null) return;
    if (this.sse.isOpen) {
      const timedOut = this.gotEventOnCurrentStream
        ? this.watchdog.streamDead()
        : this.sseOpenedMono !== null && this.nowMono() - this.sseOpenedMono > STREAM_DEAD_MS;
      if (timedOut) {
        this.closeSse();
        this.watchdog.reset();
        this.scheduleReconnect(this.watchdog.nextBackoffMs());
      }
    }
    this.syncClock();
    this.syncProjections();
  }

  private onVisibilityChange(): void {
    if (!this.started || !this.doc || this.fatalHostError !== null) return;
    if (this.doc.visibilityState === 'hidden') {
      if (this.hiddenHandle === null) {
        this.hiddenHandle = this.setTimer(() => {
          this.hiddenHandle = null;
          if (this.doc?.visibilityState === 'hidden') {
            this.hiddenClosed = true;
            this.closeSse();
            this.watchdog.reset();
            this.syncProjections();
          }
        }, HIDDEN_CLOSE_MS);
      }
      return;
    }

    // Returned to visible
    if (this.hiddenHandle !== null) {
      this.clearTimer(this.hiddenHandle);
      this.hiddenHandle = null;
    }
    const wasClosed = this.hiddenClosed || !this.sse.isOpen;
    this.hiddenClosed = false;
    if (wasClosed && !this.capacityActive) {
      if (this.reconnectHandle !== null) {
        this.clearTimer(this.reconnectHandle);
        this.reconnectHandle = null;
      }
      this.openSse();
    }
    this.refetch();
  }

  /**
   * Apply an SSE `link` event to the cached meta right away instead of waiting for the follow-up /api/meta poll.
   * The connected context is kept only while the link stays up on the same boot_seq; otherwise it is dropped until
   * the poll brings the authoritative document (fail closed for writes).
   */
  private applyLinkEvent(ev: LinkEvent): void {
    if (this.meta === null || !LINK_STATES.has(ev.state)) return;
    const prev = this.meta.exec;
    const up = ev.state === 'live' || ev.state === 'unresponsive';
    const keepConnected = up && prev.connected !== null && ev.boot_seq !== null && prev.connected.boot_seq === ev.boot_seq;
    this.meta = {
      ...this.meta,
      exec: {
        ...prev,
        state: ev.state,
        cache_epoch: ev.cache_epoch,
        exec_fresh_us: ev.exec_fresh_us,
        connected: keepConnected ? prev.connected : null,
      },
    };
  }

  private onRuntimeInfo(data: RuntimeInfoData): void {
    const next = data.lifecycle?.state ?? null;
    if (next !== this.lifecycle) {
      this.lifecycle = next;
      this.syncProjections();
    }
  }

  private handleFatalHost(message: string): void {
    this.fatalHostError = message;
    this.stop();
    this.syncProjections();
    this.syncDomReady();
  }

  private scheduleReconnect(delayMs: number): void {
    if (!this.started || this.fatalHostError !== null || this.reconnectHandle !== null) return;
    this.reconnectHandle = this.setTimer(() => {
      this.reconnectHandle = null;
      if (!this.started || this.fatalHostError !== null) return;
      this.capacityActive = false;
      void this.pollMeta();
      this.openSse();
    }, delayMs);
  }

  private rawTransport(): RawTransportState {
    return transportState({
      streamAlive: this.sse.isOpen && !this.watchdog.streamDead(),
      metaOk: this.metaOk,
      capacity: this.capacityActive,
      everConnected: this.everConnected || this.initialConnectErrors >= INITIAL_ERROR_READY_THRESHOLD,
    });
  }

  private syncClock(): void {
    this.clock.update(this.watchdog.estimatedWebNowStr(), this.watchdog.execAgeMs());
  }

  private syncProjections(): void {
    this.syncClock();
    const raw = this.rawTransport();
    const uiTransport = toUiTransport(raw);
    const lv = liveness({
      meta: this.meta,
      transport: raw,
      streamDead: this.watchdog.streamDead(),
      execAgeMs: this.watchdog.execAgeMs(),
      subsAccepted: this.subs.isAccepted,
    });

    const caps = new Set<string>(this.meta?.exec.connected?.capabilities ?? []);
    const acceptedRev: VerStr | null = this.subs.lastAcceptedRev;

    this.link.update({
      hello: this.hello,
      meta: this.meta,
      execState: this.meta?.exec.state ?? null,
      lifecycle: this.lifecycle,
      transport: uiTransport,
      live: lv.live,
      liveReason: lv.reason,
      writesLocked: this.views.writesLocked || this.fatalHostError !== null,
      capabilities: Object.freeze(caps),
      subsAccepted: this.subs.isAccepted,
      subsAcceptedRev: acceptedRev,
      fatalHostError: this.fatalHostError,
    });

    this.views.setGlobalLive(lv.live);
  }

  private syncDomReady(): void {
    const root = this.doc?.documentElement;
    if (!root) return;
    const readyBranch =
      this.gotHello || this.gotCapacity || this.initialConnectErrors >= INITIAL_ERROR_READY_THRESHOLD;
    if (readyBranch && this.metaDone) {
      root.dataset['qpReady'] = '1';
      const ui = toUiTransport(this.rawTransport());
      root.dataset['qpTransport'] = ui === 'connecting' ? 'dead' : ui;
    }
  }

  private markUnsettled(): void {
    const root = this.doc?.documentElement;
    if (root) root.dataset['qpSettled'] = '0';
    if (this.settledHandle !== null) {
      this.clearTimer(this.settledHandle);
      this.settledHandle = null;
    }
  }

  private updateSettledState(): void {
    if (this.fetcher.inFlightCount > 0 || this.subs.inFlight) {
      this.markUnsettled();
      return;
    }
    this.markUnsettled();
    if (!this.started) return;
    this.settledHandle = this.setTimer(() => {
      this.settledHandle = null;
      if (this.fetcher.inFlightCount === 0 && !this.subs.inFlight) {
        const root = this.doc?.documentElement;
        if (root) root.dataset['qpSettled'] = '1';
      }
    }, this.settledQuietMs);
  }
}
