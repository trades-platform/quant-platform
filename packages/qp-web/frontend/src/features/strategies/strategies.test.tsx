import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import type { FetchLike } from '@/lib/api';
import type { RestoreProgressRow } from '@/lib/domain';
import type { VerStr } from '@/lib/num';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';
import type { FrozenEnvelope, SubmitWriteResult } from '@/lib/writes';

import {
  executeSerialRestore,
  restoreSummary,
  startEnvelope,
  type RestoreItem,
  type StratStartParams,
} from './serialRestore';
import { StrategiesPage } from './StrategiesPage';

// ---------------------------------------------------------------- pure serial restore

const CTX = { env: 'sim', execution_group: 'g', db_id: 'a'.repeat(32), boot_seq: '7' as VerStr };
const item = (id: string, gen: string, ver: string): RestoreItem => ({
  strategy_id: id,
  generation: gen as VerStr,
  desired_ver: ver as VerStr,
  prev_exit: 'CLEAN',
});

function reply(outcome: SubmitWriteResult['outcome'], extra: Partial<SubmitWriteResult> = {}): SubmitWriteResult {
  return {
    outcome,
    http: outcome === 'EXECUTED' ? 200 : 409,
    env: null,
    receipt: { request_key: 'web.x', action: 'strat-start', scope_key: 'STRATEGY:x', state: outcome, web_instance: 'w', build_id: 'b', boot_seq: '7' },
    ...extra,
  };
}

const accepted = (opId: string) =>
  reply('EXECUTED', { env: { origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: opId, audit_id: '1' } } });

describe('strategies/serialRestore', () => {
  it('summarises exactly and never calls a partial run a success', () => {
    const rows = (...s: RestoreProgressRow<RestoreItem>['state'][]) => s.map((state) => ({ state }));
    expect(restoreSummary(rows('SUCCEEDED', 'FAILED', 'SKIPPED')).text).toBe('已完成 1/3 · 第 2 项失败 · 尚未发送 1 项');
    expect(restoreSummary(rows('FAILED', 'SKIPPED', 'SKIPPED')).text).toBe('已完成 0/3 · 第 1 项失败 · 尚未发送 2 项');
    expect(restoreSummary(rows('SUCCEEDED', 'SUCCEEDED', 'FAILED')).text).toBe('已完成 2/3 · 第 3 项失败 · 尚未发送 0 项');
    expect(restoreSummary(rows('SUCCEEDED', 'SKIPPED')).text).toBe('已完成 1/2 · 已按操作员要求停止 · 尚未发送 1 项');
    expect(restoreSummary(rows('SUCCEEDED', 'WAITING', 'PENDING')).tone).toBe('progress');
    expect(restoreSummary(rows('SUCCEEDED', 'SUCCEEDED')).text).toBe('已完成 2/2 · 全部 strat_start 长动作 SUCCEEDED');
    for (const r of [rows('SUCCEEDED', 'FAILED', 'SKIPPED'), rows('SUCCEEDED', 'SKIPPED')]) {
      expect(restoreSummary(r).text).not.toContain('恢复成功');
    }
  });

  it('sends one frozen envelope at a time and stops at the first rejected start', async () => {
    const items = [item('s1', '3', '10'), item('s2', '5', '11'), item('s3', '2', '12')];
    const envs = items.map((i) => startEnvelope(i, CTX));
    expect(new Set(envs.map((e) => e.body.request_key)).size).toBe(3);
    expect(envs[1]?.body).toMatchObject({
      scope_key: 'STRATEGY:s2',
      params: { strategy_id: 's2', generation: '5', expected_desired_ver: '11' },
    });

    const sent: string[] = [];
    const log: string[] = [];
    const submit = vi.fn(async (env: FrozenEnvelope<StratStartParams>) => {
      sent.push(env.body.params.strategy_id);
      log.push(`send:${env.body.params.strategy_id}`);
      return env.body.params.strategy_id === 's2'
        ? reply('REJECTED', { receipt: { ...reply('REJECTED').receipt, code: 'E_CONFLICT' } })
        : accepted(`op-${env.body.params.strategy_id}`);
    });
    const wait = vi.fn(async (op: string) => {
      log.push(`wait:${op}`);
      return 'SUCCEEDED';
    });
    const out = await executeSerialRestore(items, envs, { preflight: () => null, submit, wait, onUpdate: () => {}, shouldStop: () => false });

    expect(sent).toEqual(['s1', 's2']);
    expect(log).toEqual(['send:s1', 'wait:op-s1', 'send:s2']);
    expect(out.map((r) => r.state)).toEqual(['SUCCEEDED', 'FAILED', 'SKIPPED']);
    expect(out[1]?.reason).toContain('E_CONFLICT');
    expect(restoreSummary(out).text).toBe('已完成 1/3 · 第 2 项失败 · 尚未发送 1 项');
  });

  it('treats a FAILED long action or an UNKNOWN delivery as the first failure', async () => {
    const items = [item('s1', '1', '1'), item('s2', '1', '1'), item('s3', '1', '1')];
    const envs = items.map((i) => startEnvelope(i, CTX));
    const failedOp = await executeSerialRestore(items, envs, {
      preflight: () => null,
      submit: async (env) => accepted(`op-${env.body.params.strategy_id}`),
      wait: async (op) => (op === 'op-s1' ? 'FAILED' : 'SUCCEEDED'),
      onUpdate: () => {},
      shouldStop: () => false,
    });
    expect(failedOp.map((r) => r.state)).toEqual(['FAILED', 'SKIPPED', 'SKIPPED']);

    const envs2 = items.map((i) => startEnvelope(i, CTX));
    const unknown = await executeSerialRestore(items, envs2, {
      preflight: () => null,
      submit: async (env) => (env.body.params.strategy_id === 's1' ? accepted('op-s1') : reply('UNKNOWN')),
      wait: async () => 'SUCCEEDED',
      onUpdate: () => {},
      shouldStop: () => false,
    });
    expect(unknown.map((r) => r.state)).toEqual(['SUCCEEDED', 'FAILED', 'SKIPPED']);
    expect(unknown[1]?.reason).toContain('UNKNOWN');
  });
});

// ---------------------------------------------------------------- /strategies page against a real RealtimeEngine

const H32 = 'a'.repeat(32);
const H64 = 'b'.repeat(64);

class FakeEventSource implements EventSourceLike {
  readonly listeners = new Map<string, ((evt: Event) => void)[]>();
  onerror: ((evt: Event) => void) | null = null;
  addEventListener(type: string, fn: (evt: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  emit(type: string, payload: unknown): void {
    const evt = { data: JSON.stringify(payload) } as MessageEvent<string>;
    for (const fn of this.listeners.get(type) ?? []) fn(evt);
  }
  close(): void {}
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function meta(caps: string[]) {
  return {
    web: { web_instance: H32, build_id: H64, started_us: '1', server_us: '1', sse_clients: '1', sse_clients_max: '4', cache_entries: '0', exec_reconnects: '0' },
    expected: { env: 'sim', execution_group: 'g', db_id: null },
    exec: {
      state: 'live',
      cache_epoch: '1',
      exec_fresh_us: '999500000',
      observed_boot_seq: '7',
      start: { allowed: false, reason: 'RUNNING' },
      connected: { env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '7', capabilities: caps },
      last_known: null,
    },
    launch: null,
  };
}

const RUNTIME_INFO = {
  env: 'sim',
  execution_group: 'g',
  db_id: H32,
  boot_seq: '7',
  exec_state: 'READY',
  truncated: false,
  lifecycle: { state: 'RUNNING', shutdown_attempt: null, phase: null, open_orders_left: null },
  loop: { obs: { state: 'OK', sampled_us: '1' }, lag_ms: '1', lag_p99_ms: '1' },
  journal: { obs: { state: 'OK', sampled_us: '1' }, synchronous: 'FULL', wal_bytes: '0', commits_60s: '0', write_errors: '0' },
  sessions: [],
  data: { obs: { state: 'OK', sampled_us: '1' }, proc_state: 'LIVE', run_id: null, sources: [] },
  actors: [],
  children: [],
};

const lastRun = (id: string, gen: string, ver: string) => ({
  strategy_id: id,
  desired_state: 'STOPPED',
  desired_ver: ver,
  cleared: true,
  active_generation: gen,
  latest_generation: gen,
  last_run: { boot_seq: '6', generation: gen, prev_exit: 'UNCLEAN' },
  book_ver: '1',
});

interface Harness {
  readonly posts: { url: string; body: { request_key: string; params: Record<string, string> } }[];
  readonly es: FakeEventSource;
  readonly engine: RealtimeEngine;
}

function harness(views: Record<string, unknown>, onPost: (url: string, body: { params: Record<string, string> }) => Response): Harness {
  const posts: Harness['posts'] = [];
  const es = new FakeEventSource();
  const fetchMock = vi.fn<FetchLike>(async (input, init) => {
    const url = String(input);
    if (url === '/api/meta') return json(meta(['scoped_writes', 'switch_cas']));
    if (url === '/api/subscriptions') {
      const b = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
      return json({ rev: b.rev, keys_accepted: String(b.keys.length) });
    }
    if (url.startsWith('/api/actions/')) {
      const body = JSON.parse(String(init?.body)) as Harness['posts'][number]['body'];
      posts.push({ url, body });
      return onPost(url, body);
    }
    const key = url.replace('/api/views/', '');
    const data = views[key];
    if (data === undefined) return json({ origin: 'web', forwarded: false, code: 'E_NOT_FOUND' }, 404);
    return json({
      meta: { key, web_instance: H32, cache_epoch: '1', boot_seq: '7', ver: '1', as_of_us: '1000000000', age_ms: '1', stale: false, stale_reason: null },
      data,
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  const engine = new RealtimeEngine({ fetchImpl: fetchMock, eventSourceFactory: () => es, documentRef: null, scheduleRaf: null, subDebounceMs: 5 });
  return { posts, es, engine };
}

describe('/strategies serial last-run restore', () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  it('confirms the scrollable list, starts strictly in order and stops at the first failure with the exact summary', async () => {
    const views = {
      strategy_catalog: { items: [lastRun('s1', '3', '10'), lastRun('s2', '5', '11'), lastRun('s3', '2', '12')] },
      strategy_sessions: { items: [] },
      'operations?active_only=true': { items: [] },
      runtime_info: RUNTIME_INFO,
      risk_and_queues: { pauses: [] },
      baselines: { open_anomalies: [] },
      'operation?operation_id=op-1': { operation_id: 'op-1', action: 'strat_start', scope_key: 'STRATEGY:s1', strategy_id: 's1', state: 'SUCCEEDED', phase: 'LIVE', reason: null, created_us: '1', updated_us: '2' },
    };
    const h = harness(views, (url, body) =>
      body.params['strategy_id'] === 's1'
        ? json({ origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: 'op-1', audit_id: '9' } })
        : json({ origin: 'exec', status: 'ERR', code: 'E_CONFLICT', field: 'expected_desired_ver' }, 409),
    );

    render(
      <RealtimeProvider engine={h.engine}>
        <MemoryRouter initialEntries={['/strategies']}>
          <StrategiesPage />
        </MemoryRouter>
      </RealtimeProvider>,
    );
    await act(async () => {
      await Promise.resolve();
      h.es.emit('hello', { client_id: 'c1', web_instance: H32, build_id: H64, cache_epoch: '1', boot_seq: '7', web_now_us: '1000000000', exec_fresh_us: '999900000' });
    });

    const btn = await screen.findByTestId('btn-serial-restore');
    await waitFor(() => expect((btn as HTMLButtonElement).disabled).toBe(false), { timeout: 3000 });
    expect(screen.getByText('boot 6 → 7')).toBeTruthy();

    fireEvent.click(btn);
    const dialog = screen.getByTestId('serial-restore-confirm');
    const list = within(dialog).getByTestId('serial-restore-list');
    expect(list.className).toContain('overflow-y-auto');
    const rows = within(list).getAllByRole('row').slice(1);
    expect(rows.map((r) => r.querySelectorAll('td')[1]?.textContent)).toEqual(['s1', 's2', 's3']);
    expect(rows[1]?.textContent).toContain('#5');
    expect(rows[1]?.querySelectorAll('td')[3]?.textContent).toBe('11');

    const submit = within(dialog).getByTestId('confirm-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.click(within(dialog).getByTestId('confirm-ack'));
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);

    const summary = await screen.findByTestId('restore-summary', {}, { timeout: 3000 });
    await waitFor(() => expect(summary.textContent).toBe('已完成 1/3 · 第 2 项失败 · 尚未发送 1 项'), { timeout: 3000 });
    expect(summary.getAttribute('data-tone')).toBe('failed');

    const starts = h.posts.filter((p) => p.url === '/api/actions/strat-start');
    expect(starts.map((p) => p.body.params['strategy_id'])).toEqual(['s1', 's2']);
    expect(starts[0]?.body.params).toEqual({ strategy_id: 's1', generation: '3', expected_desired_ver: '10' });
    expect(starts[0]?.body.request_key).not.toBe(starts[1]?.body.request_key);
    const progress = within(screen.getByTestId('restore-progress')).getAllByRole('row').slice(1);
    expect(progress.map((r) => r.getAttribute('data-state'))).toEqual(['SUCCEEDED', 'FAILED', 'SKIPPED']);
    expect(document.body.textContent).not.toContain('恢复成功');
    h.engine.stop();
  });

  it('re-checks the live link before every item and stops unsent once the console was upgraded mid-run', async () => {
    const views = {
      strategy_catalog: { items: [lastRun('s1', '3', '10'), lastRun('s2', '5', '11'), lastRun('s3', '2', '12')] },
      strategy_sessions: { items: [] },
      'operations?active_only=true': { items: [] },
      runtime_info: RUNTIME_INFO,
      risk_and_queues: { pauses: [] },
      baselines: { open_anomalies: [] },
      'operation?operation_id=op-1': { operation_id: 'op-1', action: 'strat_start', scope_key: 'STRATEGY:s1', strategy_id: 's1', state: 'SUCCEEDED', phase: 'LIVE', reason: null, created_us: '1', updated_us: '2' },
    };
    const hello = { client_id: 'c1', web_instance: H32, build_id: H64, cache_epoch: '1', boot_seq: '7', web_now_us: '1000000000', exec_fresh_us: '999900000' };
    const h: Harness = harness(views, () => {
      // The console is upgraded while item 1 is in flight: a hello with a new build_id locks all writes.
      h.es.emit('hello', { ...hello, build_id: 'c'.repeat(64) });
      return json({ origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: 'op-1', audit_id: '9' } });
    });

    render(
      <RealtimeProvider engine={h.engine}>
        <MemoryRouter initialEntries={['/strategies']}>
          <StrategiesPage />
        </MemoryRouter>
      </RealtimeProvider>,
    );
    await act(async () => {
      await Promise.resolve();
      h.es.emit('hello', hello);
    });

    const btn = await screen.findByTestId('btn-serial-restore');
    await waitFor(() => expect((btn as HTMLButtonElement).disabled).toBe(false), { timeout: 3000 });
    fireEvent.click(btn);
    const dialog = screen.getByTestId('serial-restore-confirm');
    fireEvent.click(within(dialog).getByTestId('confirm-ack'));
    fireEvent.click(within(dialog).getByTestId('confirm-submit'));

    const summary = await screen.findByTestId('restore-summary', {}, { timeout: 3000 });
    await waitFor(() => expect(summary.textContent).toBe('已完成 1/3 · 第 2 项失败 · 尚未发送 1 项'), { timeout: 3000 });
    expect(h.engine.getLinkSnapshot().writesLocked).toBe(true);
    const starts = h.posts.filter((p) => p.url === '/api/actions/strat-start');
    expect(starts.map((p) => p.body.params['strategy_id'])).toEqual(['s1']);
    const progress = within(screen.getByTestId('restore-progress')).getAllByRole('row').slice(1);
    expect(progress.map((r) => r.getAttribute('data-state'))).toEqual(['SUCCEEDED', 'FAILED', 'SKIPPED']);
    expect(progress[1]?.textContent).toContain('未发送');
    h.engine.stop();
  });
});
