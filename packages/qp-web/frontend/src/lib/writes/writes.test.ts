import { afterEach, describe, expect, it, vi } from 'vitest';

import type { FetchLike } from '@/lib/api';
import type { DecStr, UsStr, VerStr } from '@/lib/num';
import type { LinkSnap, ViewSlot } from '@/lib/realtime';
import type { ExecLifecycleState, MetaDoc, RuntimeInfoData } from '@/types/wire';
import {
  buildWriteContext,
  classify,
  classifyWriteTier,
  consumeEnvelope,
  errorText,
  evaluateWriteGate,
  freezeEnvelope,
  newRequestKey,
  ReceiptLedger,
  receiptOutcome,
  scheduleReceiptRecovery,
  submitWrite,
  type GatedAction,
  type StorageLike,
} from './index';

const H32 = 'a'.repeat(32);
const H64 = 'b'.repeat(64);

function makeMemoryStorage(): StorageLike {
  const mem = new Map<string, string>();
  return {
    getItem: (k) => mem.get(k) ?? null,
    setItem: (k, v) => {
      mem.set(k, v);
    },
    removeItem: (k) => {
      mem.delete(k);
    },
  };
}

function makeMeta(welcomeLifecycle = 'RUNNING', over: Partial<MetaDoc['exec']> = {}): MetaDoc {
  return {
    web: {
      web_instance: H32,
      build_id: H64,
      started_us: '1' as UsStr,
      server_us: '100' as UsStr,
      sse_clients: '1' as DecStr,
      sse_clients_max: '4' as DecStr,
      cache_entries: '0' as DecStr,
      exec_reconnects: '0' as DecStr,
    },
    expected: { env: 'sim', execution_group: 'g', db_id: H32 },
    exec: {
      state: 'live',
      cache_epoch: '1' as VerStr,
      exec_fresh_us: '99' as UsStr,
      observed_boot_seq: '7' as VerStr,
      start: { allowed: false, reason: 'RUNNING' },
      connected: {
        env: 'sim',
        execution_group: 'g',
        db_id: H32,
        boot_seq: '7' as VerStr,
        lifecycle_state: welcomeLifecycle,
        capabilities: ['scoped_writes', 'resume_preview', 'switch_cas', 'pause_cancel_open'],
      },
      last_known: null,
      ...over,
    },
    launch: null,
  };
}

function makeLink(over: Partial<LinkSnap> = {}, welcomeLifecycle = 'RUNNING'): LinkSnap {
  const meta = over.meta !== undefined ? over.meta : makeMeta(welcomeLifecycle);
  return {
    hello: {
      client_id: 'c1',
      web_instance: H32,
      build_id: H64,
      cache_epoch: '1' as VerStr,
      boot_seq: '7' as VerStr,
    },
    meta,
    execState: meta?.exec.state ?? null,
    lifecycle: 'RUNNING',
    transport: 'stream',
    live: true,
    liveReason: null,
    writesLocked: false,
    capabilities: new Set(['scoped_writes', 'resume_preview', 'switch_cas', 'pause_cancel_open']),
    subsAccepted: true,
    subsAcceptedRev: '1' as VerStr,
    fatalHostError: null,
    ...over,
  };
}

function makeSlot<T = unknown>(key: string, data: T | undefined, over: Partial<ViewSlot<T>> = {}): ViewSlot<T> {
  return Object.freeze({
    key,
    status: data !== undefined ? 'ready' : 'loading',
    data,
    meta:
      data !== undefined
        ? {
            key,
            web_instance: H32,
            cache_epoch: '1' as VerStr,
            boot_seq: '7' as VerStr,
            ver: '1' as VerStr,
            as_of_us: '100' as UsStr,
            age_ms: '1' as DecStr,
            stale: false,
            stale_reason: null,
          }
        : null,
    ver: data !== undefined ? ('1' as VerStr) : null,
    stale: false,
    staleReason: null,
    errorCode: null,
    fence: 1,
    etag: null,
    subscription: 'accepted',
    accepted: true,
    ...over,
  });
}

function makeRiSlot(state: ExecLifecycleState | null, over: Partial<ViewSlot<RuntimeInfoData>> = {}): ViewSlot<RuntimeInfoData> {
  if (state === null) return makeSlot<RuntimeInfoData>('runtime_info', undefined, { status: 'loading', stale: true, ...over });
  return makeSlot<RuntimeInfoData>(
    'runtime_info',
    { lifecycle: { state, shutdown_attempt: '0' as DecStr, phase: null, open_orders_left: '0' as DecStr } } as RuntimeInfoData,
    over,
  );
}

describe('lib/writes classify, receipts, envelope, submit', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('classifies EXECUTED, REJECTED, and UNKNOWN accurately', () => {
    expect(classify(200, { origin: 'exec', status: 'OK', result: null })).toBe('EXECUTED');
    expect(classify(503, { origin: 'web', forwarded: false, code: 'E_CAPABILITY' })).toBe('REJECTED');
    expect(classify(409, { origin: 'exec', status: 'ERR', code: 'E_CONFLICT' })).toBe('REJECTED');
    expect(classify(502, { origin: 'exec', status: 'ERR', code: 'E_INTERNAL' })).toBe('UNKNOWN');
    expect(classify(502, { origin: 'web', forwarded: true, code: 'E_DELIVERY_UNKNOWN' })).toBe('UNKNOWN');
    expect(classify(0, null)).toBe('UNKNOWN');
    expect(newRequestKey(() => 'u-1')).toBe('web.u-1');
    expect(errorText('E_CONFLICT')).toContain('版本不符');
  });

  it('interprets receiptOutcome cleanly without falsely claiming not committed on read failures', () => {
    expect(receiptOutcome(200, { outcome: 'COMMITTED' }).state).toBe('EXECUTED');
    expect(receiptOutcome(200, { outcome: 'KEY_REUSED' }).state).toBe('CONFLICT');
    expect(receiptOutcome(200, { outcome: 'PRIOR_BOOT' }).done).toBe(true);
    expect(receiptOutcome(200, { outcome: 'NOT_FOUND' })).toMatchObject({ notFound: true, done: false });
    expect(receiptOutcome(501, { code: 'E_CAPABILITY' })).toMatchObject({ state: 'UNKNOWN', done: true });
    expect(receiptOutcome(503, { code: 'E_EXEC_UNAVAILABLE' })).toMatchObject({ state: 'UNKNOWN', done: false });
    expect(receiptOutcome(409, { code: 'E_INTERNAL' }).note).toContain('409 E_INTERNAL');
  });

  it('ReceiptLedger persists, voids on instance/boot mismatch, and blocks non-pause/freeze UNKNOWN writes', () => {
    const storage = makeMemoryStorage();
    const led = new ReceiptLedger(storage);
    led.add({
      request_key: 'web.1',
      action: 'strat-stop',
      scope_key: 'STRATEGY:s',
      state: 'UNKNOWN',
      web_instance: 'w',
      build_id: 'b',
      boot_seq: '3',
    });
    led.add({
      request_key: 'web.2',
      action: 'pause',
      scope_key: 'GLOBAL',
      state: 'UNKNOWN',
      web_instance: 'w',
      build_id: 'b',
      boot_seq: '3',
    });
    expect(new ReceiptLedger(storage).list()).toHaveLength(2);
    expect(led.blocking('strat-stop', 'STRATEGY:s')?.request_key).toBe('web.1');
    expect(led.blocking('strat-stop', 'STRATEGY:t')).toBeNull();
    expect(led.blocking('pause', 'GLOBAL')).toBeNull();
    expect(led.blocking('freeze', 'ACCOUNT:a')).toBeNull();
    led.add({
      request_key: 'web.3',
      action: 'strat-start',
      scope_key: 'STRATEGY:p',
      state: 'UNKNOWN',
      web_instance: 'w',
      build_id: 'b',
      boot_seq: '3',
      audit_outcome: 'PRIOR_BOOT',
    });
    expect(led.blocking('strat-start', 'STRATEGY:p')).toBeNull();
    led.voidMismatched({ web_instance: 'w', build_id: 'b', boot_seq: '4' });
    expect(led.list().map((r) => r.state)).toEqual(['VOID', 'VOID', 'VOID']);
  });

  it('freezeEnvelope builds exact 4-key body, forbids reuse, and submitWrite aborts GETs + persists SHA-256 PENDING', async () => {
    const ctx = buildWriteContext(makeMeta());
    if (!ctx) throw new Error('expected ctx');
    const env = freezeEnvelope({
      route: 'pause',
      ctx,
      scopeKey: 'ACCOUNT:acc_a',
      params: { reason: 'risk' },
      rand: () => 'uuid-1',
    });
    expect(Object.keys(env.body).sort()).toEqual(['ctx', 'params', 'request_key', 'scope_key']);
    expect(env.body.request_key).toBe('web.uuid-1');

    const storage = makeMemoryStorage();
    const ledger = new ReceiptLedger(storage);
    const events: string[] = [];
    const fetchMock = vi.fn<FetchLike>(async () => {
      events.push('post');
      // PENDING receipt must already be in sessionStorage before POST resolves
      expect(ledger.list()[0]?.state).toBe('PENDING');
      expect(ledger.list()[0]?.body_sha256).toMatch(/^[0-9a-f]{64}$/);
      return new Response(JSON.stringify({ origin: 'exec', status: 'OK', result: { pause_id: 'p-1' } }), {
        status: 200,
      });
    });

    const res = await submitWrite({
      envelope: env,
      instance: { web_instance: H32, build_id: H64, boot_seq: '7' },
      ledger,
      abortInFlightViews: () => events.push('abort'),
      fetchImpl: fetchMock,
    });
    expect(events).toEqual(['abort', 'post']);
    expect(res.outcome).toBe('EXECUTED');
    expect(ledger.list()[0]?.state).toBe('EXECUTED');
    expect(() => consumeEnvelope(env)).toThrow(/already sent/);
  });

  it('scheduleReceiptRecovery probes at 1s, 3s, 10s and stops early on COMMITTED', async () => {
    vi.useFakeTimers();
    const storage = makeMemoryStorage();
    const ledger = new ReceiptLedger(storage);
    const ctx = buildWriteContext(makeMeta());
    if (!ctx) throw new Error('expected ctx');
    const rec = ledger.add({
      request_key: 'web.rec1',
      route: 'strat-stop',
      action: 'strat-stop',
      scope_key: 'STRATEGY:s',
      state: 'UNKNOWN',
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
      body: { ctx, request_key: 'web.rec1', scope_key: 'STRATEGY:s', params: {} },
    });

    let calls = 0;
    const fetchMock = vi.fn<FetchLike>(async () => {
      calls += 1;
      return new Response(JSON.stringify({ outcome: calls < 2 ? 'NOT_FOUND' : 'COMMITTED' }), { status: 200 });
    });

    const handle = scheduleReceiptRecovery(rec, ledger, { fetchImpl: fetchMock });
    await vi.advanceTimersByTimeAsync(1_000);
    expect(calls).toBe(1);
    expect(ledger.list()[0]?.state).toBe('UNKNOWN');
    await vi.advanceTimersByTimeAsync(3_000);
    expect(calls).toBe(2);
    expect(ledger.list()[0]?.state).toBe('EXECUTED');
    await vi.advanceTimersByTimeAsync(15_000);
    expect(calls).toBe(2); // stopped early!
    handle.cancel();
  });
});

describe('lib/writes gate.ts (§4.6 truth table)', () => {
  const safetyViews = () => ({
    runtime_info: makeRiSlot('RUNNING'),
    risk_and_queues: makeSlot('risk_and_queues', {}),
    operations: makeSlot('operations', {}),
  });

  it('classifies Tier A / B / C accurately', () => {
    expect(classifyWriteTier('pause', 'ACCOUNT:a')).toBe('C');
    expect(classifyWriteTier('freeze', 'SYMBOL:a:600519.SH')).toBe('C');
    expect(classifyWriteTier('pause', 'GLOBAL')).toBe('B');
    expect(classifyWriteTier('shutdown', 'GLOBAL')).toBe('B');
    expect(classifyWriteTier('shutdown-abort', 'GLOBAL')).toBe('B');
    expect(classifyWriteTier('resume-manual', 'GLOBAL')).toBe('A');
    expect(classifyWriteTier('strat-switch', 'STRATEGY:s')).toBe('A');
    expect(classifyWriteTier('strat-start', 'STRATEGY:s')).toBe('A');
    expect(classifyWriteTier('serial-restore', 'STRATEGY:s')).toBe('A');
  });

  it('L0 failures block ALL tiers including Tier C pause/freeze', () => {
    const ri = makeRiSlot('RUNNING');
    const badLinks: LinkSnap[] = [
      makeLink({ writesLocked: true }),
      makeLink({ transport: 'dead' }),
      makeLink({ transport: 'capacity' }),
      makeLink({ meta: makeMeta('RUNNING', { state: 'lost', connected: null }) }),
      makeLink({ hello: { client_id: 'c1', web_instance: H32, build_id: H64, cache_epoch: '1' as VerStr, boot_seq: '8' as VerStr } }),
    ];
    for (const link of badLinks) {
      expect(evaluateWriteGate({ action: 'pause', scopeKey: 'ACCOUNT:a', link, runtimeInfo: ri }).enabled).toBe(false);
      expect(evaluateWriteGate({ action: 'freeze', scopeKey: 'ACCOUNT:a', link, runtimeInfo: ri }).enabled).toBe(false);
    }
  });

  it('SUBS_PENDING, subs-clipped, and STALE allow Tier C narrow pause/freeze while blocking Tier A & B', () => {
    const pendingLink = makeLink({ subsAccepted: false, live: false, liveReason: 'SUBS_PENDING' });
    const staleRi = makeRiSlot('RUNNING', { stale: true, status: 'stale', subscription: 'clipped', accepted: false });

    const narrowPause = evaluateWriteGate({
      action: 'pause',
      scopeKey: 'ACCOUNT:acc_a',
      link: pendingLink,
      runtimeInfo: staleRi,
    });
    expect(narrowPause.enabled).toBe(true);
    expect(narrowPause.tier).toBe('C');
    expect(narrowPause.lifecycleNote).toBe('生命周期为最近已知');

    const narrowFreeze = evaluateWriteGate({
      action: 'freeze',
      scopeKey: 'SYMBOL:acc_a:600519.SH',
      link: pendingLink,
      runtimeInfo: staleRi,
    });
    expect(narrowFreeze.enabled).toBe(true);

    expect(
      evaluateWriteGate({
        action: 'pause',
        scopeKey: 'GLOBAL',
        link: pendingLink,
        runtimeInfo: staleRi,
        views: safetyViews(),
      }).enabled,
    ).toBe(false);
    expect(
      evaluateWriteGate({
        action: 'resume-manual',
        scopeKey: 'ACCOUNT:acc_a',
        link: pendingLink,
        runtimeInfo: staleRi,
      }).enabled,
    ).toBe(false);
  });

  it('DRAINING allows ONLY freeze and shutdown-abort; forbids pause (narrow & global) and all other writes', () => {
    const link = makeLink();
    const ri = makeRiSlot('DRAINING');
    const views = { ...safetyViews(), runtime_info: ri };

    expect(evaluateWriteGate({ action: 'freeze', scopeKey: 'ACCOUNT:a', link, runtimeInfo: ri, views }).enabled).toBe(
      true,
    );
    expect(
      evaluateWriteGate({ action: 'shutdown-abort', scopeKey: 'GLOBAL', link, runtimeInfo: ri, views }).enabled,
    ).toBe(true);

    // Narrow pause and global pause MUST be disabled in DRAINING
    expect(evaluateWriteGate({ action: 'pause', scopeKey: 'ACCOUNT:a', link, runtimeInfo: ri, views }).enabled).toBe(
      false,
    );
    expect(evaluateWriteGate({ action: 'pause', scopeKey: 'GLOBAL', link, runtimeInfo: ri, views }).enabled).toBe(
      false,
    );

    const forbidden: GatedAction[] = [
      'shutdown',
      'data-restart',
      'withdraw',
      'strat-stop',
      'strat-restart',
      'strat-deploy',
      'resume-manual',
      'strat-switch',
      'strat-start',
    ];
    for (const act of forbidden) {
      expect(evaluateWriteGate({ action: act, scopeKey: 'STRATEGY:s', link, runtimeInfo: ri, views }).enabled).toBe(
        false,
      );
    }
  });

  it('missing runtime_info allows Tier C (server decides) and blocks Tier A & B', () => {
    const link = makeLink();
    const missingRi = makeRiSlot(null);
    expect(evaluateWriteGate({ action: 'pause', scopeKey: 'ACCOUNT:a', link, runtimeInfo: missingRi }).enabled).toBe(
      true,
    );
    expect(evaluateWriteGate({ action: 'freeze', scopeKey: 'ACCOUNT:a', link, runtimeInfo: missingRi }).enabled).toBe(
      true,
    );
    expect(
      evaluateWriteGate({ action: 'strat-stop', scopeKey: 'STRATEGY:s', link, runtimeInfo: missingRi }).enabled,
    ).toBe(false);
    expect(
      evaluateWriteGate({ action: 'resume-manual', scopeKey: 'ACCOUNT:a', link, runtimeInfo: missingRi }).enabled,
    ).toBe(false);
  });

  it('ignores meta.exec.connected.lifecycle_state (welcome) completely — only runtime_info.lifecycle.state matters', () => {
    // Welcome claims STOPPING, but runtime_info is RUNNING -> allowed!
    const linkClaimingStopping = makeLink({}, 'STOPPING');
    const riRunning = makeRiSlot('RUNNING');
    const views = safetyViews();
    expect(
      evaluateWriteGate({
        action: 'strat-start',
        scopeKey: 'STRATEGY:s',
        link: linkClaimingStopping,
        runtimeInfo: riRunning,
        views,
      }).enabled,
    ).toBe(true);

    // Welcome claims RUNNING, but runtime_info is DRAINING -> pause forbidden, shutdown-abort allowed!
    const linkClaimingRunning = makeLink({}, 'RUNNING');
    const riDraining = makeRiSlot('DRAINING');
    const drainingViews = { ...views, runtime_info: riDraining };
    expect(
      evaluateWriteGate({
        action: 'pause',
        scopeKey: 'ACCOUNT:a',
        link: linkClaimingRunning,
        runtimeInfo: riDraining,
        views: drainingViews,
      }).enabled,
    ).toBe(false);
    expect(
      evaluateWriteGate({
        action: 'shutdown-abort',
        scopeKey: 'GLOBAL',
        link: linkClaimingRunning,
        runtimeInfo: riDraining,
        views: drainingViews,
      }).enabled,
    ).toBe(true);
  });

  it('enforces capability requirements and UNKNOWN receipt blocking', () => {
    const noSwitchLink = makeLink({ capabilities: new Set(['scoped_writes']) });
    const ri = makeRiSlot('RUNNING');
    const res = evaluateWriteGate({ action: 'strat-switch', scopeKey: 'STRATEGY:s', link: noSwitchLink, runtimeInfo: ri });
    expect(res.enabled).toBe(false);
    expect(res.missingCapability).toBe('switch_cas');

    const link = makeLink();
    const blocking = {
      request_key: 'web.u1',
      action: 'strat-stop',
      scope_key: 'STRATEGY:s',
      state: 'UNKNOWN' as const,
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
    };
    expect(
      evaluateWriteGate({ action: 'strat-stop', scopeKey: 'STRATEGY:s', link, runtimeInfo: ri, blockingReceipt: blocking })
        .enabled,
    ).toBe(false);
    expect(
      evaluateWriteGate({ action: 'pause', scopeKey: 'ACCOUNT:a', link, runtimeInfo: ri, blockingReceipt: blocking })
        .enabled,
    ).toBe(true);
  });
});
