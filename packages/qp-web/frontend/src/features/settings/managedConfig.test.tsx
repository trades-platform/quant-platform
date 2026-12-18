// /settings Tier 2-D editor: stage -> apply via `qp config` (never a qp-data restart), the separate restart step with
// subscriber impact (Tier A when strategies are connected), RUN_ID_MISMATCH judged by data_config_sha256, and the
// repair UI for a broken qp.managed.toml.

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { DataRestartForConfig, isRunIdMismatch } from '@/components/domain/ConfigDataRestart';
import { RealtimeProvider } from '@/hooks/useRealtime';
import type { SubmitWriteResult } from '@/lib/writes';
import { fixtureEngine } from '@/test/fixtureEngine';

import { ManagedConfigPanel } from './ManagedConfigPanel';
import type { ConfigState, StateKey } from './settingsApi';

const A = 'a'.repeat(64);
const M0 = '0'.repeat(64);
const M1 = '1'.repeat(64);
const D0 = 'b'.repeat(64);
const D1 = 'c'.repeat(64);

function reply(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

function stubFetch(route: (url: string, init?: RequestInit) => Response | null) {
  const calls: { url: string; body: Record<string, unknown> | null }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, body: typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : null });
      return route(url, init) ?? reply(404, { origin: 'web', code: 'E_NOT_FOUND' });
    }),
  );
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function key(k: string, value: unknown, over: Partial<StateKey> = {}): StateKey {
  return {
    key: k,
    schema_key: k,
    section: k.split('.').slice(0, -1).join('.'),
    index: null,
    tier: '2-D',
    scope: 'data',
    base_value: value,
    managed_value: null,
    effective_value: value,
    explicit: true,
    redacted: false,
    inactive: false,
    inactive_reason: null,
    web_writable: true,
    ...over,
  };
}

function state(over: Partial<ConfigState> = {}): ConfigState {
  return {
    schema_ver: '1',
    config_management: 'terminal_accept',
    env: 'sim',
    execution_group: 'FIXTURE',
    data_source: 'tickflow',
    base_sha256: A,
    managed_sha256: M0,
    exec_config_sha256: 'e'.repeat(64),
    managed_exec_sha256: M0,
    data_config_sha256: D0,
    managed_file: { present: false, applied: false },
    merged: true,
    data_enabled: true,
    managed_errors: [],
    managed_entries: [],
    pending: null,
    rollback: null,
    warnings: [],
    running: { exec_state: 'live', config_sha256: 'e'.repeat(64), pending_restart: false, data_config_sha256: D0, data_pending_restart: false },
    keys: [
      key('data.symbols', ['600519.SH']),
      key('data.allowed_lateness_ms', '3000'),
      key('data.qmt.max_symbols_per_call', '50', { web_writable: false, inactive: true, inactive_reason: "data.source != 'qmt'" }),
      key('data.tickflow.final_lag_ms', '60000'),
    ],
    ...over,
  };
}

const RUNTIME = {
  env: 'sim',
  execution_group: 'FIXTURE',
  db_id: 'd'.repeat(32),
  boot_seq: '105',
  exec_state: 'READY',
  truncated: false,
  lifecycle: { state: 'RUNNING', shutdown_attempt: null, phase: null, open_orders_left: null },
  loop: { obs: { state: 'OK', sampled_us: '1' }, lag_ms: '1', lag_p99_ms: '1' },
  journal: { obs: { state: 'OK', sampled_us: '1' }, synchronous: 'FULL', wal_bytes: '0', commits_60s: '0', write_errors: '0' },
  sessions: [],
  data: { obs: { state: 'OK', sampled_us: '1' }, proc_state: 'LIVE', run_id: 'run-1', sources: [], config_sha256: D0 },
  actors: [],
  children: [{ kind: 'data', name: 'qp-data', pid: '9', proc_state: 'LIVE', run_id: 'run-1', started_us: '1', last_exit_reason: null }],
};

async function mount(node: ReactNode, views: Record<string, unknown> = { runtime_info: RUNTIME }) {
  const fx = fixtureEngine(views);
  render(<RealtimeProvider engine={fx.engine}>{node}</RealtimeProvider>);
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
  act(() => fx.hello());
  return fx;
}

describe('ManagedConfigPanel', () => {
  it('stages and applies a change, then only offers the separate qp-data restart step', async () => {
    let current = state();
    const calls = stubFetch((url) => {
      if (url === '/api/config/stage') {
        current = state({
          pending: {
            audit_id: 'cfg.1.0000abcd',
            seq: '1',
            scope: 'data',
            diff: [{ key: 'data.allowed_lateness_ms', before: '3000', after: '5000' }],
            base_sha256: A,
            managed_sha256: M0,
            preview_data_config_sha256: D1,
            ts_us: '1',
            os_user: 'op',
          },
        });
        return reply(200, { origin: 'tool', result: { ok: true, op: 'stage', idempotent: false, audit_id: 'cfg.1.0000abcd', seq: '1' } });
      }
      if (url === '/api/config/apply') {
        current = state({
          managed_sha256: M1,
          data_config_sha256: D1,
          running: { exec_state: 'live', config_sha256: 'e'.repeat(64), pending_restart: false, data_config_sha256: D0, data_pending_restart: true },
        });
        return reply(200, {
          origin: 'tool',
          result: { ok: true, op: 'apply', idempotent: false, audit_id: 'cfg.2.0000abcd', seq: '2', data_config_sha256: D1, restart_hint: 'data_restart' },
        });
      }
      return null;
    });
    function Host() {
      return <ManagedConfigPanel st={current} onChanged={() => rerender()} />;
    }
    let rerender: () => void = () => undefined;
    const fx = fixtureEngine({ runtime_info: RUNTIME, data_subscribers: { items: [], next_cursor: null } });
    const view = render(
      <RealtimeProvider engine={fx.engine}>
        <Host />
      </RealtimeProvider>,
    );
    rerender = () =>
      view.rerender(
        <RealtimeProvider engine={fx.engine}>
          <Host />
        </RealtimeProvider>,
      );
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
    act(() => fx.hello());

    const qmt = document.querySelector('tr[data-key="data.qmt.max_symbols_per_call"]') as HTMLElement;
    expect(qmt.dataset['writable']).toBe('false');
    await waitFor(() => expect((screen.getByTestId('config-stage') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.change(screen.getByTestId('data-input-data.allowed_lateness_ms'), { target: { value: '5000' } });
    fireEvent.click(screen.getByTestId('config-stage'));
    await waitFor(() => expect(calls.some((c) => c.url === '/api/config/stage')).toBe(true));
    const stage = calls.find((c) => c.url === '/api/config/stage')?.body ?? {};
    expect(stage['changes']).toEqual([{ key: 'data.allowed_lateness_ms', value: '5000' }]);
    expect(stage['expected']).toEqual({ base_sha256: A, managed_sha256: M0 });
    expect(String(stage['request_key'])).toMatch(/^web\./);
    expect((stage['ctx'] as Record<string, unknown>)['boot_seq']).toBe('105');

    const pending = await screen.findByTestId('config-pending');
    expect(within(pending).getByTestId('config-pending-diff').textContent).toContain('5000');
    fireEvent.click(screen.getByTestId('config-apply'));
    await waitFor(() => expect(calls.some((c) => c.url === '/api/config/apply')).toBe(true));
    expect(calls.find((c) => c.url === '/api/config/apply')?.body?.['scope']).toBe('data');

    const step = await screen.findByTestId('config-restart-step');
    expect(within(step).getByTestId('data-config-pending')).toBeTruthy();
    // Apply never restarts qp-data by itself: that is the operator's separate, confirmed step.
    expect(calls.some((c) => c.url.startsWith('/api/actions/'))).toBe(false);
  });

  it('lists overlay errors with per-key revert and locks staging until repaired', async () => {
    const calls = stubFetch((url) =>
      url === '/api/config/revert'
        ? reply(200, { origin: 'tool', result: { ok: true, op: 'revert', idempotent: false, audit_id: 'cfg.3.0000abcd', seq: '3', managed_errors: [] } })
        : null,
    );
    const broken = state({
      merged: false,
      managed_errors: [
        { key: 'exec.identity', code: 'E_MANAGED_FORBIDDEN', message: 'qp.managed.toml: exec.identity is not a web-managed key', revertable: true },
      ],
    });
    await mount(<ManagedConfigPanel st={broken} onChanged={() => undefined} />);
    const errors = screen.getByTestId('managed-errors');
    expect(errors.textContent).toContain('E_MANAGED_FORBIDDEN');
    expect((screen.getByTestId('config-stage') as HTMLButtonElement).disabled).toBe(true);
    await waitFor(() => expect((screen.getByTestId('managed-error-revert-exec.identity') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('managed-error-revert-exec.identity'));
    await waitFor(() => expect(calls.some((c) => c.url === '/api/config/revert')).toBe(true));
    expect(calls.find((c) => c.url === '/api/config/revert')?.body?.['key']).toBe('exec.identity');
  });
});

describe('DataRestartForConfig', () => {
  it('shows the real subscriber count and upgrades to a Tier A confirm when strategies are connected', async () => {
    await mount(<DataRestartForConfig targetSha={D1} />, {
      runtime_info: RUNTIME,
      data_subscribers: { items: [{ strategy_id: 's1', queue_depth: '0', dropped_cnt: '0', last_delivered_us: null }], next_cursor: null },
    });
    const box = screen.getByTestId('config-data-restart');
    expect(box.dataset['live']).toBe('false');
    const open = within(box).getByTestId('config-data-restart-open');
    await waitFor(() => expect(open.getAttribute('data-write-gate')).toBe('enabled'));
    fireEvent.click(open.querySelector('button') as HTMLButtonElement);
    const dlg = await screen.findByTestId('confirm-config-data-restart');
    expect(within(dlg).getByTestId('data-subscribers-count').textContent).toBe('1');
    expect(dlg.textContent).toContain('HistoryStore');
    expect(dlg.textContent).toContain('GAP');
    expect(dlg.textContent).toContain('开门');
  });

  it('reports already-live once the running qp-data carries the target fingerprint', async () => {
    await mount(<DataRestartForConfig targetSha={D0} />);
    expect(await screen.findByTestId('data-config-live')).toBeTruthy();
    expect(screen.queryByTestId('config-data-restart-open')).toBeNull();
  });

  it('recognises a RUN_ID_MISMATCH rejection', () => {
    const rejected = (env: unknown) =>
      ({ outcome: 'REJECTED', http: 409, env, receipt: { request_key: 'web.x' } }) as unknown as SubmitWriteResult;
    expect(isRunIdMismatch(rejected({ origin: 'exec', status: 'ERR', code: 'E_CONFLICT', field: 'run_id', detail: { reason: 'RUN_ID_MISMATCH' } }))).toBe(true);
    expect(isRunIdMismatch(rejected({ origin: 'exec', status: 'ERR', code: 'E_SCOPE', field: 'scope_key' }))).toBe(false);
  });
});
