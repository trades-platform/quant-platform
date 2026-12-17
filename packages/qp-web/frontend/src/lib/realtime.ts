import { getJson, postJson, viewPath } from './api';
import { cmpDec, isDecStr, type UsStr, type VerStr } from './num';
import type { HelloEvent, MetaDoc, RuntimeInfoData, StaleEvent, UpdEvent, ViewMeta } from './types';

export type TransportKind = 'connecting' | 'stream' | 'dead' | 'capacity';
export type ViewState = 'loading' | 'ready' | 'stale' | 'error';

export interface ViewSlot<T = unknown> {
  readonly key: string;
  readonly status: ViewState;
  readonly data: T | undefined;
  readonly meta: ViewMeta | null;
  readonly ver: VerStr | null;
  readonly stale: boolean;
  readonly staleReason: string | null;
  readonly errorCode: string | null;
}

export interface LinkSnap {
  readonly hello: HelloEvent | null;
  readonly meta: MetaDoc | null;
  readonly transport: TransportKind;
  readonly live: boolean;
  readonly liveReason: string | null;
  readonly lifecycle: RuntimeInfoData['lifecycle']['state'] | null;
  readonly writesLocked: boolean;
  readonly subsAccepted: boolean;
  readonly capabilities: ReadonlySet<string>;
}

export interface ClockSnap {
  readonly webNowUs: UsStr | null;
  readonly execAgeMs: number | null;
}

interface InternalSlot {
  key: string;
  status: ViewState;
  data: unknown;
  meta: ViewMeta | null;
  ver: VerStr | null;
  stale: boolean;
  staleReason: string | null;
  errorCode: string | null;
  fence: number;
  etag: string | null;
  unconditional: boolean;
  snap: ViewSlot;
}

const LIVE_MAX_AGE_MS = 5_000;
const STREAM_DEAD_MS = 20_000;
const MAX_IN_FLIGHT_GET = 2;
const PRIORITY: Record<string, number> = {
  runtime_info: 0,
  account_gates: 1,
  barriers: 1,
  risk_and_queues: 1,
  operations: 1,
  strategy_sessions: 1,
  resume_preview: 1,
};

function keyPriority(key: string): number {
  const name = key.split('?')[0] ?? key;
  return PRIORITY[name] ?? 2;
}

function makeSlotSnap(s: InternalSlot, globalLive: boolean): ViewSlot {
  const effectiveStatus: ViewState =
    s.meta === null ? (s.status === 'error' ? 'error' : 'loading') : s.stale || !globalLive ? 'stale' : 'ready';
  return Object.freeze({
    key: s.key,
    status: effectiveStatus,
    data: s.data,
    meta: s.meta,
    ver: s.ver,
    stale: s.stale || !globalLive,
    staleReason: s.stale ? s.staleReason : globalLive ? null : 'EXEC_LINK',
    errorCode: s.errorCode,
  });
}

export class RealtimeEngine {
  private readonly slots = new Map<string, InternalSlot>();
  private readonly slotListeners = new Map<string, Set<() => void>>();
  private readonly linkListeners = new Set<() => void>();
  private readonly clockListeners = new Set<() => void>();
  private readonly refs = new Map<string, number>();
  private readonly queue: string[] = [];
  private readonly inFlight = new Map<string, AbortController>();

  private es: EventSource | null = null;
  private epoch = 0;
  private hello: HelloEvent | null = null;
  private pageBuildId: string | null = null;
  private pageWebInstance: string | null = null;
  private writesLocked = false;
  private meta: MetaDoc | null = null;
  private metaDone = false;
  private transport: TransportKind = 'connecting';
  private subsAccepted = false;
  private subsInFlight = false;
  private subRev = 0;
  private connectErrors = 0;

  private lastEventMono = 0;
  private baseWebUs: bigint | null = null;
  private baseWebMono = 0;
  private execFreshUs: bigint | null = null;
  private lifecycle: RuntimeInfoData['lifecycle']['state'] | null = null;

  private tickTimer: ReturnType<typeof setInterval> | null = null;
  private subTimer: ReturnType<typeof setTimeout> | null = null;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private settledTimer: ReturnType<typeof setTimeout> | null = null;

  private linkSnap: LinkSnap;
  private clockSnap: ClockSnap = Object.freeze({ webNowUs: null, execAgeMs: null });

  constructor() {
    this.linkSnap = this.computeLinkSnap();
  }

  start(): void {
    void this.pollMeta();
    this.connectSse();
    this.tickTimer = setInterval(() => this.onTick(), 1000);
  }

  stop(): void {
    if (this.tickTimer !== null) clearInterval(this.tickTimer);
    if (this.subTimer !== null) clearTimeout(this.subTimer);
    if (this.retryTimer !== null) clearTimeout(this.retryTimer);
    if (this.settledTimer !== null) clearTimeout(this.settledTimer);
    this.es?.close();
    this.es = null;
    this.abortInFlightViews();
  }

  subscribeView = (key: string, cb: () => void): (() => void) => {
    let set = this.slotListeners.get(key);
    if (!set) {
      set = new Set();
      this.slotListeners.set(key, set);
    }
    set.add(cb);
    return () => {
      set?.delete(cb);
    };
  };

  getViewSnapshot = <T = unknown>(key: string): ViewSlot<T> => {
    const s = this.ensureSlot(key);
    return s.snap as ViewSlot<T>;
  };

  subscribeLink = (cb: () => void): (() => void) => {
    this.linkListeners.add(cb);
    return () => this.linkListeners.delete(cb);
  };

  getLinkSnapshot = (): LinkSnap => this.linkSnap;

  subscribeClock = (cb: () => void): (() => void) => {
    this.clockListeners.add(cb);
    return () => this.clockListeners.delete(cb);
  };

  getClockSnapshot = (): ClockSnap => this.clockSnap;

  retain(key: string): () => void {
    this.ensureSlot(key);
    const prev = this.refs.get(key) ?? 0;
    this.refs.set(key, prev + 1);
    if (prev === 0) {
      if (this.hello !== null) {
        this.scheduleSubs();
        this.enqueueFetch(key);
      }
    }
    return () => {
      const next = (this.refs.get(key) ?? 1) - 1;
      if (next <= 0) {
        this.refs.delete(key);
        this.inFlight.get(key)?.abort();
        this.inFlight.delete(key);
        this.scheduleSubs();
      } else {
        this.refs.set(key, next);
      }
    };
  }

  refetch(keys?: readonly string[]): void {
    const list = keys ?? [...this.refs.keys()];
    for (const key of list) {
      const s = this.ensureSlot(key);
      s.fence += 1;
      s.unconditional = true;
      this.enqueueFetch(key);
    }
  }

  abortInFlightViews(): void {
    for (const ctl of this.inFlight.values()) ctl.abort();
    this.inFlight.clear();
    this.queue.length = 0;
  }

  private ensureSlot(key: string): InternalSlot {
    let s = this.slots.get(key);
    if (!s) {
      s = {
        key,
        status: 'loading',
        data: undefined,
        meta: null,
        ver: null,
        stale: true,
        staleReason: 'EXEC_LINK',
        errorCode: null,
        fence: 0,
        etag: null,
        unconditional: true,
        snap: Object.freeze({
          key,
          status: 'loading',
          data: undefined,
          meta: null,
          ver: null,
          stale: true,
          staleReason: 'EXEC_LINK',
          errorCode: null,
        }),
      };
      this.slots.set(key, s);
    }
    return s;
  }

  private emitSlot(s: InternalSlot): void {
    const next = makeSlotSnap(s, this.linkSnap.live);
    if (
      next.status === s.snap.status &&
      next.data === s.snap.data &&
      next.ver === s.snap.ver &&
      next.stale === s.snap.stale &&
      next.staleReason === s.snap.staleReason &&
      next.errorCode === s.snap.errorCode
    ) {
      return;
    }
    s.snap = next;
    const set = this.slotListeners.get(s.key);
    if (set) {
      for (const fn of set) fn();
    }
  }

  private emitAllSlots(): void {
    for (const s of this.slots.values()) this.emitSlot(s);
  }

  private currentWebNowUs(): bigint | null {
    if (this.baseWebUs === null) return null;
    const deltaMs = Math.max(0, Math.floor(performance.now() - this.baseWebMono));
    return this.baseWebUs + BigInt(deltaMs) * 1000n;
  }

  private currentExecAgeMs(): number | null {
    const now = this.currentWebNowUs();
    if (now === null || this.execFreshUs === null) return null;
    const diff = (now - this.execFreshUs) / 1000n;
    return Number(diff < 0n ? 0n : diff);
  }

  private computeLinkSnap(): LinkSnap {
    const age = this.currentExecAgeMs();
    const streamDead =
      this.transport === 'stream' && this.lastEventMono > 0 && performance.now() - this.lastEventMono > STREAM_DEAD_MS;
    let live = true;
    let liveReason: string | null = null;
    if (this.transport === 'capacity') {
      live = false;
      liveReason = 'CAPACITY';
    } else if (this.transport === 'dead') {
      live = false;
      liveReason = 'CONSOLE_DOWN';
    } else if (this.meta === null) {
      live = false;
      liveReason = 'CONNECTING';
    } else if (this.transport !== 'stream') {
      live = false;
      liveReason = 'NO_STREAM';
    } else if (streamDead) {
      live = false;
      liveReason = 'STREAM_DEAD';
    } else if (this.meta.exec.state !== 'live') {
      live = false;
      liveReason = `EXEC_${this.meta.exec.state.toUpperCase()}`;
    } else if (age !== null && age > LIVE_MAX_AGE_MS) {
      live = false;
      liveReason = 'EXEC_STALE';
    } else if (!this.subsAccepted) {
      live = false;
      liveReason = 'SUBS_PENDING';
    }

    return Object.freeze({
      hello: this.hello,
      meta: this.meta,
      transport: this.transport,
      live,
      liveReason,
      lifecycle: this.lifecycle,
      writesLocked: this.writesLocked,
      subsAccepted: this.subsAccepted,
      capabilities: new Set(this.meta?.exec.connected?.capabilities ?? []),
    });
  }

  private publishLink(): void {
    const next = this.computeLinkSnap();
    const prev = this.linkSnap;
    const changed =
      next.hello !== prev.hello ||
      next.meta !== prev.meta ||
      next.transport !== prev.transport ||
      next.live !== prev.live ||
      next.liveReason !== prev.liveReason ||
      next.lifecycle !== prev.lifecycle ||
      next.writesLocked !== prev.writesLocked ||
      next.subsAccepted !== prev.subsAccepted;
    if (!changed) return;
    this.linkSnap = next;
    this.updateReadyDataset();
    for (const fn of this.linkListeners) fn();
    if (next.live !== prev.live) this.emitAllSlots();
  }

  private publishClock(): void {
    const webNow = this.currentWebNowUs();
    const next: ClockSnap = Object.freeze({
      webNowUs: webNow === null ? null : (webNow.toString() as UsStr),
      execAgeMs: this.currentExecAgeMs(),
    });
    if (next.webNowUs === this.clockSnap.webNowUs && next.execAgeMs === this.clockSnap.execAgeMs) return;
    this.clockSnap = next;
    for (const fn of this.clockListeners) fn();
  }

  private updateReadyDataset(): void {
    const root = globalThis.document?.documentElement;
    if (!root) return;
    root.dataset.qpTransport = this.transport;
    const ready =
      this.metaDone && (this.hello !== null || this.transport === 'capacity' || this.connectErrors >= 3);
    if (ready) root.dataset.qpReady = '1';
  }

  private touchSettled(busy: boolean): void {
    const root = globalThis.document?.documentElement;
    if (!root) return;
    if (this.settledTimer !== null) clearTimeout(this.settledTimer);
    if (busy || this.inFlight.size > 0 || this.queue.length > 0 || this.subsInFlight) {
      root.dataset.qpSettled = '0';
      return;
    }
    this.settledTimer = setTimeout(() => {
      if (this.inFlight.size === 0 && this.queue.length === 0 && !this.subsInFlight) {
        root.dataset.qpSettled = '1';
      }
    }, 350);
  }

  private async pollMeta(): Promise<void> {
    const res = await getJson<MetaDoc>('/api/meta');
    if (res.status === 200 && res.body) {
      this.meta = res.body;
      if (isDecStr(res.body.web.server_us)) {
        this.baseWebUs = BigInt(res.body.web.server_us);
        this.baseWebMono = performance.now();
      }
    }
    this.metaDone = true;
    this.publishLink();
    this.publishClock();
  }

  private feedClock(raw: Record<string, unknown>): void {
    this.lastEventMono = performance.now();
    if (isDecStr(raw.web_now_us)) {
      this.baseWebUs = BigInt(raw.web_now_us);
      this.baseWebMono = performance.now();
    }
    if (isDecStr(raw.exec_fresh_us)) {
      this.execFreshUs = BigInt(raw.exec_fresh_us);
    } else if (isDecStr(raw.as_of_us)) {
      this.execFreshUs = BigInt(raw.as_of_us);
    }
  }

  private connectSse(): void {
    if (this.retryTimer !== null) clearTimeout(this.retryTimer);
    this.es?.close();
    this.epoch += 1;
    const myEpoch = this.epoch;
    this.abortInFlightViews();
    this.transport = 'connecting';
    this.subsAccepted = false;
    this.publishLink();

    const es = new EventSource('/api/events');
    this.es = es;
    const names = ['hello', 'upd', 'stale', 'link', 'fresh', 'ping', 'job', 'capacity'] as const;
    for (const name of names) {
      es.addEventListener(name, (evt) => {
        if (myEpoch !== this.epoch) return;
        let data: Record<string, unknown>;
        try {
          data = JSON.parse((evt as MessageEvent<string>).data) as Record<string, unknown>;
        } catch {
          return;
        }
        this.handleEvent(name, data);
      });
    }
    es.onerror = () => {
      if (myEpoch !== this.epoch) return;
      es.close();
      this.connectErrors += 1;
      this.transport = 'dead';
      this.publishLink();
      this.retryTimer = setTimeout(() => this.connectSse(), 2000);
    };
  }

  private handleEvent(name: string, raw: Record<string, unknown>): void {
    this.feedClock(raw);
    if (name === 'capacity') {
      this.transport = 'capacity';
      this.es?.close();
      this.publishLink();
      this.retryTimer = setTimeout(() => this.connectSse(), 30_000);
      return;
    }
    this.connectErrors = 0;
    this.transport = 'stream';

    if (name === 'hello') {
      const h = raw as unknown as HelloEvent;
      if (this.pageBuildId === null) {
        this.pageBuildId = h.build_id;
        this.pageWebInstance = h.web_instance;
      } else if (h.build_id !== this.pageBuildId || h.web_instance !== this.pageWebInstance) {
        this.writesLocked = true;
      }
      const prev = this.hello;
      this.hello = h;
      if (!prev || prev.cache_epoch !== h.cache_epoch || prev.web_instance !== h.web_instance) {
        for (const s of this.slots.values()) {
          s.stale = true;
          s.etag = null;
          s.ver = null;
          s.fence += 1;
          s.unconditional = true;
        }
        void this.pollMeta();
      }
      this.scheduleSubs();
      for (const k of this.refs.keys()) this.enqueueFetch(k);
    } else if (name === 'upd') {
      const u = raw as unknown as UpdEvent;
      if (this.hello && u.cache_epoch === this.hello.cache_epoch && this.refs.has(u.key)) {
        const s = this.ensureSlot(u.key);
        if (s.ver === null || cmpDec(u.ver, s.ver) > 0 || s.stale) {
          this.enqueueFetch(u.key);
        }
      }
    } else if (name === 'stale') {
      const st = raw as unknown as StaleEvent;
      const targets = st.all ? [...this.slots.keys()] : (st.keys ?? []);
      for (const k of targets) {
        const s = this.ensureSlot(k);
        s.stale = true;
        s.staleReason = 'STALE';
        s.fence += 1;
        s.unconditional = true;
        this.emitSlot(s);
        if (this.refs.has(k)) this.enqueueFetch(k);
      }
    } else if (name === 'link') {
      void this.pollMeta();
    }

    this.publishLink();
    this.publishClock();
  }

  private scheduleSubs(): void {
    if (this.subTimer !== null) clearTimeout(this.subTimer);
    this.subsAccepted = false;
    this.touchSettled(true);
    this.subTimer = setTimeout(() => void this.syncSubs(), 50);
  }

  private async syncSubs(): Promise<void> {
    if (!this.hello) return;
    const keys = [...this.refs.keys()].sort();
    this.subRev += 1;
    const myEpoch = this.epoch;
    this.subsInFlight = true;
    this.touchSettled(true);
    const res = await postJson('/api/subscriptions', {
      client_id: this.hello.client_id,
      rev: String(this.subRev),
      keys,
    });
    if (myEpoch !== this.epoch) return;
    this.subsInFlight = false;
    this.subsAccepted = res.status === 200;
    this.publishLink();
    this.touchSettled(false);
  }

  private enqueueFetch(key: string): void {
    if (!this.queue.includes(key)) {
      this.queue.push(key);
      this.queue.sort((a, b) => keyPriority(a) - keyPriority(b));
    }
    this.touchSettled(true);
    this.drainQueue();
  }

  private drainQueue(): void {
    while (this.inFlight.size < MAX_IN_FLIGHT_GET && this.queue.length > 0) {
      const key = this.queue.shift();
      if (!key) break;
      if (this.inFlight.has(key)) continue;
      void this.fetchOne(key);
    }
    if (this.inFlight.size === 0 && this.queue.length === 0) {
      this.touchSettled(false);
    }
  }

  private async fetchOne(key: string): Promise<void> {
    const myEpoch = this.epoch;
    const s = this.ensureSlot(key);
    const fence = s.fence;
    const etag = s.unconditional ? null : s.etag;
    const ctl = new AbortController();
    this.inFlight.set(key, ctl);

    try {
      const headers: Record<string, string> = { Accept: 'application/json' };
      if (etag) headers['If-None-Match'] = etag;
      const resp = await fetch(viewPath(key), { cache: 'no-store', headers, signal: ctl.signal });
      if (myEpoch !== this.epoch) return;

      if (resp.status === 304) {
        if (fence === s.fence) {
          const stHdr = resp.headers.get('QP-Stale');
          if (stHdr === 'true' || stHdr === 'false') s.stale = stHdr === 'true';
          s.status = s.stale ? 'stale' : 'ready';
          this.emitSlot(s);
        }
      } else if (resp.status === 200) {
        const doc = (await resp.json().catch(() => null)) as { meta?: ViewMeta; data?: unknown } | null;
        if (myEpoch !== this.epoch) return;
        if (doc?.meta && isDecStr(doc.meta.ver) && fence >= s.fence) {
          if (s.ver === null || cmpDec(doc.meta.ver, s.ver) >= 0) {
            s.data = doc.data;
            s.meta = doc.meta;
            s.ver = doc.meta.ver;
            s.stale = doc.meta.stale;
            s.staleReason = doc.meta.stale_reason;
            s.errorCode = null;
            s.etag = resp.headers.get('ETag');
            s.unconditional = false;
            s.status = s.stale ? 'stale' : 'ready';
            if (isDecStr(doc.meta.as_of_us)) {
              const asOf = BigInt(doc.meta.as_of_us);
              if (this.execFreshUs === null || asOf > this.execFreshUs) this.execFreshUs = asOf;
            }
            if (key === 'runtime_info' && doc.data && typeof doc.data === 'object') {
              const ri = doc.data as RuntimeInfoData;
              if (ri.lifecycle?.state) {
                this.lifecycle = ri.lifecycle.state;
                this.publishLink();
              }
            }
            this.emitSlot(s);
          }
        }
      } else {
        const errBody = (await resp.json().catch(() => null)) as { code?: string } | null;
        s.stale = true;
        s.errorCode = errBody?.code ?? `HTTP_${resp.status}`;
        if (s.meta === null) s.status = 'error';
        this.emitSlot(s);
      }
    } catch {
      if (myEpoch === this.epoch && !ctl.signal.aborted) {
        s.stale = true;
        if (s.meta === null) s.status = 'error';
        this.emitSlot(s);
      }
    } finally {
      this.inFlight.delete(key);
      this.drainQueue();
    }
  }

  private onTick(): void {
    this.publishClock();
    this.publishLink();
  }
}
