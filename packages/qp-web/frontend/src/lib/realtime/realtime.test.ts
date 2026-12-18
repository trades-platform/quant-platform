import { afterEach, describe, expect, it, vi } from 'vitest';

import type { FetchLike } from '@/lib/api';
import type { DecStr, UsStr, VerStr } from '@/lib/num';
import type { HelloEvent, MetaDoc, ViewEnvelope } from '@/types/wire';
import {
  ACCEPTED,
  DROP_FENCE,
  DROP_INSTANCE,
  DROP_MALFORMED,
  DROP_VER,
  gatingLifecycle,
  liveness,
  LIVENESS_TEXT,
  RealtimeEngine,
  safetyViewsBlock,
  safetyViewsNotReady,
  STREAM_DEAD_MS,
  transportState,
  ViewFetcher,
  ViewStore,
  Watchdog,
  type EventSourceLike,
} from './index';

const H32 = 'a'.repeat(32);
const H32_B = 'c'.repeat(32);
const H64 = 'b'.repeat(64);
const H64_B = 'd'.repeat(64);

function makeHello(over: Partial<HelloEvent> = {}): HelloEvent {
  return {
    web_instance: H32,
    web_ver: '0.1.0',
    build_id: H64,
    client_id: 'c1',
    cache_epoch: '1' as VerStr,
    boot_seq: '7' as VerStr,
    web_now_us: '1000000000' as UsStr,
    exec_fresh_us: '999500000' as UsStr,
    ...over,
  };
}

function makeEnv(ver: string, stale = false, over: Record<string, unknown> = {}): ViewEnvelope<{ ver: string }> {
  return {
    meta: {
      key: 'k',
      web_instance: H32,
      cache_epoch: '1' as VerStr,
      boot_seq: '7' as VerStr,
      ver: ver as VerStr,
      as_of_us: '1000000000' as UsStr,
      age_ms: '10' as DecStr,
      stale,
      stale_reason: stale ? 'LAGGING' : null,
      ...over,
    },
    data: { ver },
  };
}

function makeMeta(over: Partial<MetaDoc> = {}): MetaDoc {
  return {
    web: {
      web_instance: H32,
      build_id: H64,
      started_us: '1' as UsStr,
      server_us: '1000000000' as UsStr,
      sse_clients: '1' as DecStr,
      sse_clients_max: '4' as DecStr,
      cache_entries: '0' as DecStr,
      exec_reconnects: '0' as DecStr,
    },
    expected: { env: 'sim', execution_group: 'g', db_id: null },
    exec: {
      state: 'live',
      cache_epoch: '1' as VerStr,
      exec_fresh_us: '999500000' as UsStr,
      observed_boot_seq: '7' as VerStr,
      start: { allowed: false, reason: 'RUNNING' },
      connected: {
        env: 'sim',
        execution_group: 'g',
        db_id: H32,
        boot_seq: '7' as VerStr,
        capabilities: ['scoped_writes'],
      },
      last_known: null,
    },
    launch: null,
    ...over,
  };
}

class FakeEventSource implements EventSourceLike {
  readonly listeners = new Map<string, ((evt: Event) => void)[]>();
  onerror: ((evt: Event) => void) | null = null;
  closed = false;

  addEventListener(type: string, listener: (evt: Event) => void): void {
    const arr = this.listeners.get(type) ?? [];
    arr.push(listener);
    this.listeners.set(type, arr);
  }

  emit(type: string, payload: unknown): void {
    const evt = { data: JSON.stringify(payload) } as MessageEvent<string>;
    for (const fn of this.listeners.get(type) ?? []) fn(evt);
  }

  triggerError(): void {
    this.onerror?.({} as Event);
  }

  close(): void {
    this.closed = true;
  }
}

describe('lib/realtime ViewStore', () => {
  it('starts NOT_LOADED and enforces BigInt monotonic ver acceptance', () => {
    const st = new ViewStore();
    expect(st.view('k')).toEqual({ state: 'NOT_LOADED', data: undefined, meta: null });
    st.onHello(makeHello());
    const t1 = st.beginFetch('k');
    const t2 = st.beginFetch('k');
    expect(st.accept(t2, makeEnv('9007199254740993'))).toBe(ACCEPTED);
    expect(st.accept(t1, makeEnv('9007199254740992'))).toBe(DROP_VER);
    expect(st.view<{ ver: string }>('k').data?.ver).toBe('9007199254740993');
    expect(st.view('k').state).toBe('LIVE');
  });

  it('drops wrong instance, epoch, malformed, or pre-stale fence GETs', () => {
    const st = new ViewStore();
    st.onHello(makeHello());
    const t = st.beginFetch('k');
    expect(st.accept(t, makeEnv('1', false, { web_instance: H32_B }))).toBe(DROP_INSTANCE);
    expect(st.accept(t, makeEnv('1', false, { cache_epoch: '0' }))).toBe(DROP_INSTANCE);
    expect(st.accept(t, { meta: { ver: 1 as unknown as VerStr, stale: false } } as never)).toBe(DROP_MALFORMED);

    const old = st.beginFetch('k');
    st.onStale({ keys: ['k'] });
    expect(st.accept(old, makeEnv('5'))).toBe(DROP_FENCE);
    const fresh = st.beginFetch('k');
    expect(st.accept(fresh, makeEnv('5'))).toBe(ACCEPTED);
    st.onStale({ all: true });
    expect(st.view('k').state).toBe('STALE');
  });

  it('clears STALE on same ver with stale=false, locks writes on build/instance change, resets ver on restart', () => {
    const st = new ViewStore();
    st.onHello(makeHello());
    st.accept(st.beginFetch('k'), makeEnv('5', true));
    expect(st.view('k').state).toBe('STALE');
    expect(st.accept(st.beginFetch('k'), makeEnv('5', false))).toBe(ACCEPTED);
    expect(st.view('k').state).toBe('LIVE');

    expect(st.onHello(makeHello({ cache_epoch: '2' as VerStr })).epochChanged).toBe(true);
    expect(st.writesLocked).toBe(false);
    expect(st.accept(st.beginFetch('k'), makeEnv('1', false, { cache_epoch: '2' }))).toBe(ACCEPTED);

    expect(st.onHello(makeHello({ cache_epoch: '2' as VerStr, build_id: H64_B })).writesLocked).toBe(true);

    const st2 = new ViewStore();
    st2.onHello(makeHello());
    st2.accept(st2.beginFetch('k'), makeEnv('50'), '"e"');
    expect(st2.onHello(makeHello({ web_instance: H32_B })).writesLocked).toBe(true);
    const afterRestart = st2.beginFetch('k');
    expect(afterRestart.etag).toBeNull();
    expect(st2.accept(afterRestart, makeEnv('1', false, { web_instance: H32_B }))).toBe(ACCEPTED);
  });

  it('handles 304 Not Modified and unconditional first GET after fence bump', () => {
    const st = new ViewStore();
    st.onHello(makeHello());
    st.accept(st.beginFetch('k'), makeEnv('3'), '"e"');
    expect(st.acceptNotModified(st.beginFetch('k'), { cacheEpoch: '1', ver: '3', asOfUs: null, stale: true })).toBe(
      ACCEPTED,
    );
    expect(st.view('k').state).toBe('STALE');
    expect(st.acceptNotModified(st.beginFetch('k'), { cacheEpoch: '1', ver: '3', asOfUs: null, stale: false })).toBe(
      ACCEPTED,
    );
    expect(st.view('k').state).toBe('LIVE');
    expect(st.acceptNotModified(st.beginFetch('k'), { cacheEpoch: '2', ver: '3', asOfUs: null, stale: false })).toBe(
      DROP_INSTANCE,
    );
    expect(st.acceptNotModified(st.beginFetch('k'), { cacheEpoch: '1', ver: '4', asOfUs: null, stale: false })).toBe(
      DROP_VER,
    );
    expect(st.acceptNotModified(st.beginFetch('k'), { cacheEpoch: '1', ver: '3', asOfUs: null, stale: null })).toBe(
      DROP_MALFORMED,
    );

    const before = st.beginFetch('k');
    expect(before.etag).toBe('"e"');
    st.bumpFence(['k']);
    expect(st.acceptNotModified(before, { cacheEpoch: '1', ver: '3', asOfUs: null, stale: false })).toBe(DROP_FENCE);
    const after = st.beginFetch('k');
    expect(after.etag).toBeNull();
    expect(st.accept(after, makeEnv('3'), '"e2"')).toBe(ACCEPTED);
    expect(st.beginFetch('k').etag).toBe('"e2"');
  });

  it('isolates per-key listener buckets and preserves frozen snapshot identity across 10 unrelated updates', () => {
    const st = new ViewStore();
    st.onHello(makeHello());
    st.setSubscriptionState('keyA', 'accepted');
    st.setSubscriptionState('keyB', 'accepted');
    st.accept(st.beginFetch('keyA'), makeEnv('1', false, { key: 'keyA' }));
    const snapA0 = st.getSnapshot('keyA');
    expect(Object.isFrozen(snapA0)).toBe(true);

    const spyA = vi.fn();
    st.subscribe('keyA', spyA);

    for (let i = 1; i <= 10; i += 1) {
      st.accept(st.beginFetch('keyB'), makeEnv(String(i), false, { key: 'keyB' }));
    }
    expect(spyA).toHaveBeenCalledTimes(0);
    expect(st.getSnapshot('keyA')).toBe(snapA0);
  });

  it('onUpd filters by epoch, subscription, and monotonic ver', () => {
    const st = new ViewStore();
    st.onHello(makeHello());
    expect(st.onUpd({ key: 'k', ver: '1' as VerStr, cache_epoch: '1' as VerStr })).toBe(false);
    st.addSub('k');
    expect(st.onUpd({ key: 'k', ver: '1' as VerStr, cache_epoch: '1' as VerStr })).toBe(true);
    st.accept(st.beginFetch('k'), makeEnv('3'));
    expect(st.onUpd({ key: 'k', ver: '2' as VerStr, cache_epoch: '1' as VerStr })).toBe(false);
    expect(st.onUpd({ key: 'k', ver: '4' as VerStr, cache_epoch: '1' as VerStr })).toBe(true);
    expect(st.onUpd({ key: 'k', ver: '9' as VerStr, cache_epoch: '0' as VerStr })).toBe(false);
  });
});

describe('lib/realtime ViewFetcher', () => {
  it('keeps a re-enqueued GET tracked after cancelKey of the same key', async () => {
    const signals: AbortSignal[] = [];
    const fetchImpl: FetchLike = (_input, init) =>
      new Promise<Response>((_resolve, reject) => {
        const signal = init?.signal;
        if (!signal) throw new Error('missing signal');
        signals.push(signal);
        signal.addEventListener('abort', () => {
          reject(new DOMException('aborted', 'AbortError'));
        });
      });
    const activity: number[] = [];
    const store = new ViewStore({ scheduleRaf: null });
    const fetcher = new ViewFetcher(
      store,
      {
        isRetained: () => true,
        onRuntimeInfo: () => undefined,
        onActivityChange: (n) => activity.push(n),
        onFatalHost: () => undefined,
      },
      { fetchImpl },
    );

    fetcher.enqueue('k');
    fetcher.cancelKey('k');
    fetcher.enqueue('k');
    expect(signals).toHaveLength(2);
    expect(signals[0]?.aborted).toBe(true);
    activity.length = 0;

    // Let GET#1's rejection and finally block run.
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
    await new Promise((r) => setTimeout(r, 0));

    expect(fetcher.inFlightCount).toBe(1);
    expect(activity).not.toContain(0);

    fetcher.abortAll();
    expect(signals[1]?.aborted).toBe(true);
    expect(fetcher.inFlightCount).toBe(0);
    expect(activity.at(-1)).toBe(0);
  });
});

describe('lib/realtime Watchdog & liveness', () => {
  it('tracks stream liveness, estimated web clock freshness, backoff, and backwards clock fail-closed', () => {
    let now = 0;
    const w = new Watchdog(() => now);
    expect(w.streamDead()).toBe(true);
    expect(w.execStale()).toBe(true);
    w.feed('fresh', { web_now_us: '1000000000', exec_fresh_us: '999000000' });
    expect(w.streamDead()).toBe(false);
    expect(w.execAgeMs()).toBe(1000);
    expect(w.execStale()).toBe(false);
    now = 4500;
    expect(w.execAgeMs()).toBe(5500);
    expect(w.execStale()).toBe(true);
    now = 4000;
    w.feed('ping', { web_now_us: '1000004000', exec_fresh_us: '1000003000' });
    expect(w.execStale()).toBe(false);
    now = 4000 + STREAM_DEAD_MS + 1;
    expect(w.streamDead()).toBe(true);
    // Backwards clock
    now = 1000;
    expect(w.streamDead()).toBe(true);
    expect(w.execAgeMs()).toBeNull();
    // Backoff 1 -> 2 -> 5 -> 5, reset on hello
    expect([w.nextBackoffMs(), w.nextBackoffMs(), w.nextBackoffMs(), w.nextBackoffMs()]).toEqual([
      1000, 2000, 5000, 5000,
    ]);
    w.feed('hello', {});
    expect(w.nextBackoffMs()).toBe(1000);
  });

  it('projects transportState, liveness, safetyViews, and gatingLifecycle', () => {
    expect(transportState({ streamAlive: true, metaOk: false, capacity: false })).toBe('stream');
    expect(transportState({ streamAlive: false, metaOk: true, capacity: false })).toBe('no_stream');
    expect(transportState({ streamAlive: false, metaOk: true, capacity: true })).toBe('capacity');
    expect(transportState({ streamAlive: false, metaOk: false, capacity: false })).toBe('console_down');
    expect(transportState({ streamAlive: false, metaOk: null, capacity: false, everConnected: false })).toBe(
      'connecting',
    );

    const ok = { meta: makeMeta(), transport: 'stream' as const, streamDead: false, execAgeMs: 100, subsAccepted: true };
    expect(liveness(ok)).toEqual({ live: true, reason: null });
    expect(liveness({ ...ok, execAgeMs: null }).reason).toBe('FRESHNESS_UNKNOWN');
    expect(liveness({ ...ok, execAgeMs: 5001 }).reason).toBe('EXEC_STALE');
    expect(liveness({ ...ok, subsAccepted: false }).reason).toBe('SUBS_PENDING');
    expect(liveness({ ...ok, streamDead: true }).reason).toBe('STREAM_DEAD');
    expect(liveness({ ...ok, transport: 'capacity' }).reason).toBe('CAPACITY');
    expect(LIVENESS_TEXT['SUBS_PENDING']).toBe('订阅登记中');

    expect(
      safetyViewsNotReady({
        runtime_info: { state: 'LIVE' },
        risk_and_queues: { state: 'STALE' },
        operations: { state: 'LIVE' },
      }),
    ).toEqual({ view: 'risk_and_queues', state: 'STALE' });
    expect(safetyViewsBlock({ runtime_info: { state: 'LIVE' }, risk_and_queues: { state: 'LIVE' }, operations: { state: 'LIVE' } })).toBeNull();
    expect(gatingLifecycle({ data: { lifecycle: { state: 'DRAINING', shutdown_attempt: null, phase: null, open_orders_left: null } } })).toBe('DRAINING');
    expect(gatingLifecycle(null)).toBeNull();
  });
});

describe('lib/realtime RealtimeEngine integration', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  function makeFakeDoc() {
    const dataset: Record<string, string> = {};
    const listeners = new Map<string, (() => void)[]>();
    let visibilityState: DocumentVisibilityState = 'visible';
    return {
      documentElement: { dataset },
      get visibilityState() {
        return visibilityState;
      },
      setVisibility(v: DocumentVisibilityState) {
        visibilityState = v;
        for (const fn of listeners.get('visibilitychange') ?? []) fn();
      },
      addEventListener(type: string, fn: () => void) {
        const arr = listeners.get(type) ?? [];
        arr.push(fn);
        listeners.set(type, arr);
      },
      removeEventListener(type: string, fn: () => void) {
        const arr = listeners.get(type) ?? [];
        const i = arr.indexOf(fn);
        if (i >= 0) arr.splice(i, 1);
      },
    };
  }

  it('sets data-qp-ready across all 3 branches (hello, capacity, 3x initial error) + data-qp-settled', async () => {
    vi.useFakeTimers();

    // Branch 1: hello + /api/meta -> qpReady="1", qpTransport="stream", then qpSettled="1" after 500ms quiet
    {
      const sources: FakeEventSource[] = [];
      const doc = makeFakeDoc();
      const fetchMock = vi.fn<FetchLike>(async (input) => {
        const url = String(input);
        if (url === '/api/meta') return new Response(JSON.stringify(makeMeta()), { status: 200 });
        if (url === '/api/subscriptions') return new Response(JSON.stringify({ rev: '1', keys_accepted: '1' }), { status: 200 });
        return new Response(JSON.stringify(makeEnv('1', false, { key: 'runtime_info' })), { status: 200 });
      });

      const engine = new RealtimeEngine({
        fetchImpl: fetchMock,
        eventSourceFactory: () => {
          const es = new FakeEventSource();
          sources.push(es);
          return es;
        },
        documentRef: doc as unknown as Document,
        scheduleRaf: null,
        subDebounceMs: 10,
      });

      engine.retain('runtime_info');
      engine.start();
      await vi.advanceTimersByTimeAsync(0);
      expect(doc.documentElement.dataset['qpReady']).toBeUndefined();

      sources[0]?.emit('hello', makeHello());
      await vi.advanceTimersByTimeAsync(20);
      expect(doc.documentElement.dataset['qpReady']).toBe('1');
      expect(doc.documentElement.dataset['qpTransport']).toBe('stream');
      expect(doc.documentElement.dataset['qpSettled']).toBe('0');

      await vi.advanceTimersByTimeAsync(500);
      expect(doc.documentElement.dataset['qpSettled']).toBe('1');

      // An upd immediately clears qpSettled until quiet again
      sources[0]?.emit('upd', { key: 'runtime_info', ver: '2', cache_epoch: '1' });
      expect(doc.documentElement.dataset['qpSettled']).toBe('0');
      await vi.advanceTimersByTimeAsync(550);
      expect(doc.documentElement.dataset['qpSettled']).toBe('1');
      engine.stop();
    }

    // Branch 2: capacity (never receives hello!) + /api/meta -> qpReady="1", qpTransport="capacity"
    {
      const sources: FakeEventSource[] = [];
      const doc = makeFakeDoc();
      const fetchMock = vi.fn<FetchLike>(async () => new Response(JSON.stringify(makeMeta()), { status: 200 }));
      const engine = new RealtimeEngine({
        fetchImpl: fetchMock,
        eventSourceFactory: () => {
          const es = new FakeEventSource();
          sources.push(es);
          return es;
        },
        documentRef: doc as unknown as Document,
        scheduleRaf: null,
      });
      engine.start();
      await vi.advanceTimersByTimeAsync(0);
      sources[0]?.emit('capacity', { max_clients: '4', retry_after_s: '30' });
      expect(doc.documentElement.dataset['qpReady']).toBe('1');
      expect(doc.documentElement.dataset['qpTransport']).toBe('capacity');
      expect(engine.getLinkSnapshot().transport).toBe('capacity');
      engine.stop();
    }

    // Branch 3: 3x initial SSE errors + failed /api/meta -> qpReady="1", qpTransport="dead"
    {
      const sources: FakeEventSource[] = [];
      const doc = makeFakeDoc();
      const fetchMock = vi.fn<FetchLike>(async () => {
        throw new Error('offline');
      });
      const engine = new RealtimeEngine({
        fetchImpl: fetchMock,
        eventSourceFactory: () => {
          const es = new FakeEventSource();
          sources.push(es);
          return es;
        },
        documentRef: doc as unknown as Document,
        scheduleRaf: null,
      });
      engine.start();
      await vi.advanceTimersByTimeAsync(0);
      sources[0]?.triggerError();
      expect(doc.documentElement.dataset['qpReady']).toBeUndefined();
      await vi.advanceTimersByTimeAsync(1_000);
      sources[1]?.triggerError();
      expect(doc.documentElement.dataset['qpReady']).toBeUndefined();
      await vi.advanceTimersByTimeAsync(2_000);
      sources[2]?.triggerError();
      expect(doc.documentElement.dataset['qpReady']).toBe('1');
      expect(doc.documentElement.dataset['qpTransport']).toBe('dead');
      engine.stop();
    }
  });

  it('handles E_SUB_LIMIT by marking lowest-priority key subs-clipped and restores it when a slot frees', async () => {
    vi.useFakeTimers();
    const sources: FakeEventSource[] = [];
    const doc = makeFakeDoc();
    const subLimit = 2;

    const fetchMock = vi.fn<FetchLike>(async (input, init) => {
      const url = String(input);
      if (url === '/api/meta') return new Response(JSON.stringify(makeMeta()), { status: 200 });
      if (url === '/api/subscriptions') {
        const body = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
        if (body.keys.length > subLimit) {
          return new Response(JSON.stringify({ origin: 'web', forwarded: false, code: 'E_SUB_LIMIT' }), { status: 409 });
        }
        return new Response(JSON.stringify({ rev: body.rev, keys_accepted: String(body.keys.length) }), { status: 200 });
      }
      const key = url.replace('/api/views/', '');
      return new Response(JSON.stringify(makeEnv('1', false, { key })), { status: 200 });
    });

    const engine = new RealtimeEngine({
      fetchImpl: fetchMock,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      documentRef: doc as unknown as Document,
      scheduleRaf: null,
      subDebounceMs: 10,
    });

    const relP0 = engine.retain('runtime_info'); // P0
    const relP1 = engine.retain('barriers'); // P1
    const relP2 = engine.retain('audit_tail'); // P2 -> should be clipped!

    engine.start();
    await vi.advanceTimersByTimeAsync(0);
    sources[0]?.emit('hello', makeHello());
    await vi.advanceTimersByTimeAsync(50);

    expect(engine.getViewSnapshot('runtime_info').subscription).toBe('accepted');
    expect(engine.getViewSnapshot('barriers').subscription).toBe('accepted');
    expect(engine.getViewSnapshot('audit_tail').subscription).toBe('clipped');
    expect(engine.getViewSnapshot('audit_tail').status).toBe('subs-clipped');

    // Release barriers -> audit_tail recovers automatically
    relP1();
    await vi.advanceTimersByTimeAsync(50);
    expect(engine.getViewSnapshot('audit_tail').subscription).toBe('accepted');
    expect(engine.getViewSnapshot('audit_tail').status).toBe('ready');

    relP0();
    relP2();
    engine.stop();
  });

  it('retries a subscription POST that failed without a known code instead of sticking until the next hello', async () => {
    vi.useFakeTimers();
    const sources: FakeEventSource[] = [];
    let subCalls = 0;
    const fetchMock = vi.fn<FetchLike>(async (input, init) => {
      const url = String(input);
      if (url === '/api/meta') return new Response(JSON.stringify(makeMeta()), { status: 200 });
      if (url === '/api/subscriptions') {
        subCalls += 1;
        if (subCalls === 1) return new Response('upstream exploded', { status: 500 });
        if (subCalls === 2) throw new Error('network down');
        const body = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
        return new Response(JSON.stringify({ rev: body.rev, keys_accepted: String(body.keys.length) }), { status: 200 });
      }
      return new Response(JSON.stringify(makeEnv('1', false, { key: 'runtime_info' })), { status: 200 });
    });
    const engine = new RealtimeEngine({
      fetchImpl: fetchMock,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      documentRef: makeFakeDoc() as unknown as Document,
      scheduleRaf: null,
      subDebounceMs: 10,
    });
    engine.retain('runtime_info');
    engine.start();
    await vi.advanceTimersByTimeAsync(0);
    sources[0]?.emit('hello', makeHello());
    await vi.advanceTimersByTimeAsync(20);
    expect(subCalls).toBe(1);
    expect(engine.getLinkSnapshot().subsAccepted).toBe(false);

    await vi.advanceTimersByTimeAsync(1_000); // first backoff step
    expect(subCalls).toBe(2);
    expect(engine.getLinkSnapshot().subsAccepted).toBe(false);

    await vi.advanceTimersByTimeAsync(2_000); // second backoff step
    expect(subCalls).toBe(3);
    expect(engine.getLinkSnapshot().subsAccepted).toBe(true);
    expect(engine.getViewSnapshot('runtime_info').subscription).toBe('accepted');

    await vi.advanceTimersByTimeAsync(60_000); // accepted: no further retries
    expect(subCalls).toBe(3);
    engine.stop();
  });

  it('applies an SSE link state at once and never lets an older /api/meta reply overwrite a newer one', async () => {
    vi.useFakeTimers();
    const sources: FakeEventSource[] = [];
    const metaReplies: ((r: Response) => void)[] = [];
    const fetchMock = vi.fn<FetchLike>(async (input, init) => {
      const url = String(input);
      if (url === '/api/meta') return new Promise<Response>((resolve) => metaReplies.push(resolve));
      if (url === '/api/subscriptions') {
        const body = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
        return new Response(JSON.stringify({ rev: body.rev, keys_accepted: String(body.keys.length) }), { status: 200 });
      }
      return new Response(JSON.stringify(makeEnv('1', false, { key: 'runtime_info' })), { status: 200 });
    });
    const engine = new RealtimeEngine({
      fetchImpl: fetchMock,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      documentRef: makeFakeDoc() as unknown as Document,
      scheduleRaf: null,
    });
    const live = () => new Response(JSON.stringify(makeMeta()), { status: 200 });
    const lost = () =>
      new Response(JSON.stringify(makeMeta({ exec: { ...makeMeta().exec, state: 'lost', connected: null } })), {
        status: 200,
      });
    const link = (state: string) => ({ state, cache_epoch: '1', boot_seq: '7', exec_fresh_us: '999500000' });

    engine.start();
    await vi.advanceTimersByTimeAsync(0);
    metaReplies[0]?.(live());
    await vi.advanceTimersByTimeAsync(0);
    sources[0]?.emit('hello', makeHello());
    expect(engine.getLinkSnapshot().execState).toBe('live');

    // The link event applies before its own /api/meta poll (#2) answers; the connected context is dropped.
    sources[0]?.emit('link', link('lost'));
    expect(engine.getLinkSnapshot().execState).toBe('lost');
    expect(engine.getLinkSnapshot().meta?.exec.connected).toBeNull();

    // Back up: state applies at once, but writes wait for the authoritative meta (connected stays null).
    sources[0]?.emit('link', link('live'));
    expect(engine.getLinkSnapshot().execState).toBe('live');
    expect(engine.getLinkSnapshot().meta?.exec.connected).toBeNull();

    // Poll #3 (after the newest link) answers first; the slower poll #2 then answers with the older "lost" doc.
    metaReplies[2]?.(live());
    await vi.advanceTimersByTimeAsync(0);
    expect(engine.getLinkSnapshot().meta?.exec.connected?.boot_seq).toBe('7');
    metaReplies[1]?.(lost());
    await vi.advanceTimersByTimeAsync(0);
    expect(engine.getLinkSnapshot().execState).toBe('live');
    expect(engine.getLinkSnapshot().meta?.exec.connected).not.toBeNull();

    // Concurrent plain polls: the older reply arriving last is dropped as well.
    const first = engine.pollMeta();
    const second = engine.pollMeta();
    metaReplies[4]?.(live());
    metaReplies[3]?.(lost());
    await Promise.all([first, second]);
    expect(engine.getLinkSnapshot().execState).toBe('live');
    engine.stop();
  });

  it('closes SSE after hidden > 30s and reconnects + refetches on visible', async () => {
    vi.useFakeTimers();
    const sources: FakeEventSource[] = [];
    const doc = makeFakeDoc();
    let getCount = 0;

    const fetchMock = vi.fn<FetchLike>(async (input) => {
      const url = String(input);
      if (url === '/api/meta') return new Response(JSON.stringify(makeMeta()), { status: 200 });
      if (url === '/api/subscriptions') return new Response(JSON.stringify({ rev: '1', keys_accepted: '1' }), { status: 200 });
      getCount += 1;
      return new Response(JSON.stringify(makeEnv(String(getCount), false, { key: 'runtime_info' })), { status: 200 });
    });

    const engine = new RealtimeEngine({
      fetchImpl: fetchMock,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      documentRef: doc as unknown as Document,
      scheduleRaf: null,
      subDebounceMs: 10,
    });

    engine.retain('runtime_info');
    engine.start();
    await vi.advanceTimersByTimeAsync(0);
    sources[0]?.emit('hello', makeHello());
    await vi.advanceTimersByTimeAsync(30);
    const beforeHide = getCount;

    doc.setVisibility('hidden');
    await vi.advanceTimersByTimeAsync(30_000);
    expect(sources[0]?.closed).toBe(true);

    doc.setVisibility('visible');
    await vi.advanceTimersByTimeAsync(10);
    expect(sources.length).toBeGreaterThanOrEqual(2);
    expect(getCount).toBeGreaterThan(beforeHide);
    engine.stop();
  });

  it('enforces max 2 in-flight GETs with P0 > P1 > P2 priority and retries E_SUB_REV', async () => {
    vi.useFakeTimers();
    const sources: FakeEventSource[] = [];
    const doc = makeFakeDoc();
    let inFlight = 0;
    let maxSeen = 0;
    const order: string[] = [];
    let subCalls = 0;

    const resolvers: (() => void)[] = [];
    const fetchMock = vi.fn<FetchLike>(async (input, init) => {
      const url = String(input);
      if (url === '/api/meta') return new Response(JSON.stringify(makeMeta()), { status: 200 });
      if (url === '/api/subscriptions') {
        subCalls += 1;
        const body = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
        if (subCalls === 1) {
          return new Response(JSON.stringify({ origin: 'web', forwarded: false, code: 'E_SUB_REV' }), { status: 409 });
        }
        return new Response(JSON.stringify({ rev: body.rev, keys_accepted: String(body.keys.length) }), { status: 200 });
      }
      const key = url.replace('/api/views/', '');
      order.push(key);
      inFlight += 1;
      maxSeen = Math.max(maxSeen, inFlight);
      await new Promise<void>((resolve) => {
        resolvers.push(() => {
          inFlight -= 1;
          resolve();
        });
      });
      return new Response(JSON.stringify(makeEnv('1', false, { key })), { status: 200 });
    });

    const engine = new RealtimeEngine({
      fetchImpl: fetchMock,
      eventSourceFactory: () => {
        const es = new FakeEventSource();
        sources.push(es);
        return es;
      },
      documentRef: doc as unknown as Document,
      scheduleRaf: null,
      subDebounceMs: 10,
    });

    // Retain in reverse priority order: P2, P1, P0, P2
    engine.retain('audit_tail');
    engine.retain('barriers');
    engine.retain('runtime_info');
    engine.retain('baselines');

    engine.start();
    await vi.advanceTimersByTimeAsync(0);
    sources[0]?.emit('hello', makeHello());
    await vi.advanceTimersByTimeAsync(20);

    // Only 2 GETs should be in-flight at once, starting with P0 then P1
    expect(maxSeen).toBe(2);
    expect(order.slice(0, 2)).toEqual(['runtime_info', 'barriers']);
    // E_SUB_REV automatically retried with incremented rev and succeeded
    expect(subCalls).toBe(2);
    expect(engine.getLinkSnapshot().subsAccepted).toBe(true);

    while (resolvers.length > 0) {
      resolvers.shift()?.();
      await vi.advanceTimersByTimeAsync(0);
    }
    expect(maxSeen).toBe(2);
    expect(order).toHaveLength(4);
    engine.stop();
  });
});
