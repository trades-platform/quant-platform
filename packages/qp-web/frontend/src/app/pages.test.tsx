import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, onTestFinished, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import { fixtureEngine, FX_NOW_US } from '@/test/fixtureEngine';

import { AppRoutes } from './router';

const T = FX_NOW_US;

const GATES = {
  items: [
    { account_id: 'acc1', account_type: 'STOCK', gate_open: false, readiness: 'READY', open_barriers: '1', unknown_cnt: '1', reasons: ['MANUAL_HOLD'] },
    { account_id: 'acc2', account_type: 'CREDIT', gate_open: true, readiness: 'RECONCILING', open_barriers: '0', unknown_cnt: '0', reasons: [] },
  ],
};

const intent = (cid: string, over: Record<string, unknown>) => ({
  cid,
  account_id: 'acc1',
  strategy_id: 's1',
  book: 'main',
  generation: '4',
  target_id: '1092',
  symbol: '600519.SH',
  biz: 'BUY',
  side: 'BUY',
  qty: '100',
  filled_qty: '0',
  price_e4: '123450',
  dispatch_state: 'ACKED',
  gateway_state: 'ACCEPTED',
  cancel_state: 'NONE',
  created_us: T,
  ...over,
});

const RQ = {
  pauses: [
    { pause_id: 'p-m1', scope_type: 'ACCOUNT', scope_key: 'ACCOUNT:acc1', kind: 'MANUAL', pause_ver: '2', state: 'ACTIVE', reason: 'risk-check', created_us: T },
    { pause_id: 'p-sd', scope_type: 'GLOBAL', scope_key: 'GLOBAL', kind: 'SHUTDOWN', pause_ver: '1', state: 'ACTIVE', reason: 'eod', verify_audit_id: null, created_us: T },
    { pause_id: 'p-old', scope_type: 'ACCOUNT', scope_key: 'ACCOUNT:acc2', kind: 'MANUAL', pause_ver: '5', state: 'RELEASED', reason: 'done', created_us: T },
  ],
  fee_overflow_accounts: [],
  queues: [{ account_id: 'acc1', p0: '0', p1: '3', p2: '0', p3: '1', tokens_e4: '180000' }],
};

const obs = (state: string) => ({ state, sampled_us: T });

const RUNTIME = {
  env: 'sim',
  execution_group: 'FIXTURE',
  db_id: 'd'.repeat(32),
  boot_seq: '105',
  exec_state: 'READY',
  truncated: false,
  lifecycle: { state: 'DRAINING', shutdown_attempt: '2', phase: null, open_orders_left: '3' },
  loop: { obs: obs('OK'), lag_ms: '2', lag_p99_ms: '6', lag_max_ms: '40' },
  journal: { obs: obs('STALE'), synchronous: 'FULL', db_bytes: '9007199254740993', wal_bytes: '1048576', commits_60s: '428', write_errors: '0' },
  sessions: [{ domain: { broker_id: 'sim', gateway_id: 'gw1', identity: 'qpx' }, session_gen: '105:1', state: 'LIVE' }],
  readiness: [],
  caps: [
    {
      account_id: 'acc1',
      biz: ['BUY', 'SELL'],
      price_types: ['LIMIT'],
      markets: ['SH', 'SZ'],
      instrument_classes: ['MAIN', 'ETF'],
      orders_per_min: '120',
      cancels_per_min: '60',
    },
  ],
  ref: { obs: obs('DISABLED'), subscribed_cnt: '0', subscribe_cap: '1000', ref_gen: '8', stale_cnt: '0' },
  recon: { obs: obs('UNOBSERVED'), last_verify_us: null, open_anomalies: '0' },
  ctl: { obs: obs('OK'), conn_count: '2', reads_60s: '194', read_p99_us: '420', slow_disconnects: '1' },
  gateway: { obs: { state: 'UNOBSERVED', sampled_us: null }, known_paused: null },
  data: {
    obs: obs('OK'),
    proc_state: 'LIVE',
    run_id: '105:7',
    feed_addr: '127.0.0.1:9100',
    sources: [{ source_id: 'tick_ref', role: 'REFERENCE', status: 'GAP', lag_ms: '1800', last_recv_us: T, reconnects: '3' }],
  },
  actors: [
    { account_id: 'acc1', gate_open: false, readiness: 'READY', mailbox_depth: '0', active_intents: '2', unknown_cnt: '1', unknown_oldest_us: T, cancel_p0_p3: ['0', '3', '0', '1'] },
  ],
  children: [
    { kind: 'data', name: 'qp-data', pid: '14700', proc_state: 'LIVE', started_us: T },
    { kind: 'strategy', name: 's1', pid: null, proc_state: 'EXITED', started_us: null, last_exit_reason: 'CRASH' },
  ],
};

const BARRIERS = {
  barriers: [
    { barrier_id: '42', account_id: 'acc1', scope_level: 'SYMBOL', symbol: '600519.SH', reason: 'UNEXPECTED_EXT_ORDER', state: 'MANUAL_HOLD', state_ver: '3', created_us: T },
  ],
  watermarks: [],
  replay_marks: [],
};

const LEDGER = {
  account_id: 'acc1',
  cash_rows: [
    {
      account_id: 'acc1',
      strategy_id: 's1',
      book: 'main',
      budget_cap_e4: '10000000000',
      settled_cash_e4: '9007199254740993',
      reserved_cash_e4: '12345',
      pending_fill_cash_e4: '0',
      fee_est_e4: '50',
      commission_obs_e4: '0',
      commission_obs_missing_cnt: '0',
      fee_settled_e4: '0',
      fee_adj_e4: '0',
      realized_pnl_e4: '-25000',
    },
  ],
  position_rows: [
    {
      account_id: 'acc1',
      strategy_id: 's1',
      book: 'main',
      symbol: '600519.SH',
      total_qty: '300',
      yesterday_sellable_qty: '200',
      today_bought_qty: '100',
      reserved_sell_qty: '0',
      pending_fill_signed_qty: '-100',
      avg_cost_e4: '16889000',
    },
  ],
};

const BASE_VIEWS: Record<string, unknown> = {
  account_gates: GATES,
  risk_and_queues: RQ,
  runtime_info: RUNTIME,
  barriers: BARRIERS,
  baselines: { open_anomalies: [] },
  platform_config: {
    config_sha256: 'a'.repeat(64),
    accounts: [{ account_id: 'acc1', account_type: 'STOCK', entity_id: 'ent-1', enabled_biz: ['BUY', 'SELL'], capital_cap_e4: '50000000000' }],
    enabled_algos: [],
    max_legs: '8',
    max_strategies: '16',
  },
  ledger_detail: { ...LEDGER, direction_locks: [], unallocated: [{ account_id: 'acc1', cash_delta_e4: '-500', positions: [] }] },
  strategy_sessions: { items: [] },
  data_subscribers: { items: [{ strategy_id: 's1', queue_depth: '0', dropped_cnt: '0', last_delivered_us: T }], next_cursor: null },
  'open_intents?account_id=acc1': {
    items: [
      intent('c-big', { qty: '9007199254740993', price_e4: '123450' }),
      intent('c-unk', { dispatch_state: 'UNKNOWN', price_e4: '98700', side: 'SELL', biz: 'SELL' }),
    ],
    truncated: true,
    total: '600',
  },
  'open_intents?account_id=acc2': { items: [], truncated: false, total: '0' },
  'book_ledger?account_id=acc1': LEDGER,
  'activity?before=9223372036854775807&kind=orders': {
    items: [{ kind: 'orders', record_id: 'o-2', ts_us: T, account_id: 'acc1', strategy_id: 's1', book: 'main', generation: '4', target_id: '1092', symbol: '600519.SH', summary: 'BUY 100 @ 12.345 FILLED' }],
    next_before: '1765951000000000',
  },
  'activity?before=1765951000000000&kind=orders': {
    items: [{ kind: 'orders', record_id: 'o-1', ts_us: '1765950000000000', account_id: 'acc1', strategy_id: 's1', book: 'main', generation: '4', target_id: '1091', symbol: '000001.SZ', summary: 'SELL 200 CANCELLED' }],
    next_before: null,
  },
  operations: {
    items: [
      { operation_id: 'op-1', action: 'strat_switch', scope_key: 'STRATEGY:s1', strategy_id: 's1', state: 'RUNNING', phase: 'VERIFY', reason: null, created_us: T, updated_us: T },
      { operation_id: 'op-0', action: 'strat_stop', scope_key: 'STRATEGY:s2', strategy_id: 's2', state: 'FAILED', phase: 'CANCEL', reason: 'NOT_CLEARED', created_us: T, updated_us: '1765950000000000' },
    ],
  },
  audit_tail: {
    items: [
      { audit_id: '9007199254740993', ts_us: T, action: 'pause', scope_key: 'ACCOUNT:acc1', result_code: 'OK', os_user: 'trader', peer_pid: '14800', request_key: 'web.0001' },
      { audit_id: '9007199254740992', ts_us: T, action: 'withdraw', scope_key: 'BOOK:s1:main', result_code: 'E_CONFLICT', os_user: 'trader', peer_pid: null, request_key: 'web.0002' },
    ],
    next_before: '9007199254740992',
  },
  'audit_tail?before=9007199254740992': {
    items: [{ audit_id: '9007199254740991', ts_us: T, action: 'shutdown', scope_key: 'GLOBAL', result_code: 'OK', os_user: 'ops', peer_pid: '1', request_key: 'cli.0003' }],
    next_before: null,
  },
  env_refs: { catalog_ver: '3', items: [{ env_id: 'b'.repeat(64), refs: ['s1@4'] }] },
};

const JOBS = {
  jobs: [{ job_id: '1765951234-abcd', kind: 'build-env', state: 'RUNNING', phase: 'INSTALL', created_us: T }],
};

async function renderAt(path: string, views: Record<string, unknown> = BASE_VIEWS, stale?: ReadonlySet<string>) {
  const fx = fixtureEngine(views, stale ? { stale } : {});
  render(
    <RealtimeProvider engine={fx.engine}>
      <MemoryRouter initialEntries={[path]}>
        <AppRoutes />
      </MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
  act(() => fx.hello());
  return fx;
}

const frameOf = (testId: string) => screen.getByTestId(testId);
const waitReady = (testId: string) => waitFor(() => expect(frameOf(testId).getAttribute('data-state')).toBe('ready'));

const DRAINING_ONLY = '平台停机排空（DRAINING）中，仅允许 freeze 与中止停机';

/** A gated write entry: `enabled`, or disabled with its visible reason (linked via aria-describedby). */
function writeEntry(testId: string): { enabled: boolean; why: string | null } {
  const wrap = screen.getByTestId(testId);
  const btn = wrap.querySelector('button') as HTMLButtonElement;
  const why = document.getElementById(btn.getAttribute('aria-describedby') ?? '')?.textContent ?? null;
  expect(wrap.getAttribute('data-write-gate')).toBe(btn.disabled ? 'disabled' : 'enabled');
  return { enabled: !btn.disabled, why };
}

const untilEntry = (testId: string, enabled: boolean) =>
  waitFor(() => expect(writeEntry(testId).enabled).toBe(enabled));

describe('/ overview', () => {
  it('inline account links use the 44px touch-target class; section links get a 44px hit area on touch', async () => {
    await renderAt('/');
    const acctLink = await waitFor(() => {
      const a = document.querySelector<HTMLAnchorElement>('a[href="/accounts/acc1"].qp-rail-link');
      expect(a).not.toBeNull();
      return a as HTMLAnchorElement;
    });
    expect(acctLink.textContent).toBe('acc1');
    const css = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8').replace(/\s+/g, ' ');
    const coarse = /@media \(pointer: coarse\) \{ \.qp-section-link, \.qp-rail-link \{([^}]*)\}/.exec(css)?.[1] ?? '';
    expect(coarse).toContain('min-height: 44px');
    expect(coarse).toContain('min-width: 44px');
    expect(coarse).toContain('display: inline-flex');
    const narrow = /\.qp-section-link, \.qp-rail-link, \.qp-dt-sort \{([^}]*)\}/.exec(css)?.[1] ?? '';
    expect(narrow).toContain('min-height: 44px');
    expect(/\.qp-section-link, \.qp-rail-link \{ display: inline-flex;/.test(css)).toBe(true);
  });

  it('labels a faulty source alert in plain words, keeping the raw kind as the data hook', async () => {
    await renderAt('/');
    const alert = await waitFor(() => {
      const li = document.querySelector<HTMLElement>('.qp-exc-row[data-kind="REFERENCE 数据源"]');
      expect(li).not.toBeNull();
      return li as HTMLElement;
    });
    expect(alert.getAttribute('data-level')).toBe('P1');
    expect(alert.textContent).toContain('警告 · 定价源');
    expect(alert.textContent).toContain('行情缺口 · 阻塞下单定价');
  });
});

describe('/orders', () => {
  it('renders per-account open intents with exact >2^53 quantities and aligned prices', async () => {
    await renderAt('/orders');
    await waitReady('intents-acc1');
    const acc1 = frameOf('intents-acc1');
    const big = within(acc1).getByText('9,007,199,254,740,993');
    expect(big.getAttribute('data-raw')).toBe('9007199254740993');
    // Column-aligned price decimals: 12.345 and 9.870 share three fraction digits.
    expect(within(acc1).getByText('12.345')).toBeTruthy();
    expect(within(acc1).getByText('9.870')).toBeTruthy();
    expect(within(acc1).getByText('▲')).toBeTruthy();
    expect(within(acc1).getByText('卖')).toBeTruthy();
    expect(within(acc1).getAllByText('UNKNOWN').length).toBeGreaterThan(0);
    expect(acc1.textContent).toContain('已截断 · 共 600 笔');
    await waitFor(() => expect(frameOf('intents-acc2').getAttribute('data-state')).toBe('empty'));
    expect(frameOf('intents-acc2').textContent).toContain('账户 acc2 当前没有活动单');
  });

  it('shows the P0–P3 cancel queue', async () => {
    await renderAt('/orders');
    await waitReady('queues');
    const row = within(frameOf('queues')).getByText('acc1').closest('tr') as HTMLElement;
    expect(row.textContent).toContain('18.00');
  });

  it('pages closed history as point-in-time snapshots with CursorPager', async () => {
    const fx = await renderAt('/orders');
    await waitReady('activity-orders');
    const hist = frameOf('activity-orders');
    expect(within(hist).getByText('BUY 100 @ 12.345 FILLED')).toBeTruthy();
    expect(hist.querySelector('.qp-pager-note')?.textContent).toMatch(/^时点快照/);
    expect(fx.fetched).toContain('activity?before=9223372036854775807&kind=orders');
    expect((within(hist).getByRole('button', { name: /更新/ }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(within(hist).getByRole('button', { name: /更早/ }));
    await waitFor(() => expect(within(frameOf('activity-orders')).getByText('SELL 200 CANCELLED')).toBeTruthy());
    expect(fx.fetched).toContain('activity?before=1765951000000000&kind=orders');
    expect((within(frameOf('activity-orders')).getByRole('button', { name: /更早/ }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(within(frameOf('activity-orders')).getByRole('button', { name: /更新/ }));
    await waitFor(() => expect(within(frameOf('activity-orders')).getByText('BUY 100 @ 12.345 FILLED')).toBeTruthy());
  });

  it('a stale open_intents snapshot keeps its rows inside the STALE frame', async () => {
    await renderAt('/orders', BASE_VIEWS, new Set(['open_intents?account_id=acc1']));
    await waitFor(() => expect(frameOf('intents-acc1').getAttribute('data-state')).toBe('stale'));
    expect(within(frameOf('intents-acc1')).getByText('9,007,199,254,740,993')).toBeTruthy();
    expect(frameOf('intents-acc1').textContent).toContain('数据过期 · 推送滞后');
  });
});

describe('/modules', () => {
  it('distinguishes OK / STALE / DISABLED / UNOBSERVED / absent observations', async () => {
    await renderAt('/modules');
    await waitReady('modules-core');
    const obsOf = (title: string) => screen.getByTestId(`module-${title}`).getAttribute('data-obs');
    expect(obsOf('事件循环')).toBe('OK');
    expect(obsOf('Journal')).toBe('STALE');
    expect(obsOf('参考报价缓存')).toBe('DISABLED');
    expect(obsOf('对账器（全局）')).toBe('UNOBSERVED');
    expect(obsOf('Gateway / Agent')).toBe('UNOBSERVED');
    expect(obsOf('告警与机外心跳')).toBe('ABSENT');
    expect(screen.getByTestId('module-参考报价缓存').textContent).toContain('该模块在当前配置下未启用');
    expect(screen.getByTestId('module-告警与机外心跳').textContent).toContain('此 qp-exec 未提供该模块的观测字段');
    // STALE keeps the last sample (exact beyond 2^53) instead of hiding it.
    expect(within(screen.getByTestId('module-Journal')).getByText('9,007,199,254,740,993')).toBeTruthy();
  });

  it('renders lifecycle, actors with the UNKNOWN stopwatch, children and REFERENCE source faults', async () => {
    await renderAt('/modules');
    await waitReady('modules-core');
    expect(screen.getByTestId('lifecycle').querySelector('[aria-current="step"]')?.textContent).toBe('DRAINING');
    const actors = screen.getByTestId('actors');
    expect(within(actors).getByText('1').closest('.qp-pill')).not.toBeNull();
    expect(actors.querySelector('.qp-stopwatch')?.textContent).toMatch(/^\d\d:\d\d$/);
    expect(within(screen.getByTestId('children')).getByText('已退出')).toBeTruthy();
    expect(screen.getByTestId('sources').textContent).toContain('阻塞下单定价');
    // data-restart is a Tier B write: refused while DRAINING, with the reason next to the button.
    await waitFor(() => expect(writeEntry('write-data-restart-modules').why).toBe(DRAINING_ONLY));
  });

  it('links to the qp-data page for the bar explorer instead of embedding it', async () => {
    await renderAt('/modules');
    await waitReady('modules-core');
    const entry = screen.getByTestId('data-explorer-entry');
    expect(within(entry).getByTestId('link-data-explorer').getAttribute('href')).toBe('/modules/data');
    expect(screen.queryByTestId('data-bar-explorer')).toBeNull();
  });

  it('drills down into qp-data from the module card and from valid source ids', async () => {
    await renderAt('/modules');
    await waitReady('modules-core');
    expect(within(screen.getByTestId('module-qp-data')).getByTestId('link-data-module').getAttribute('href')).toBe('/modules/data');
    expect(within(screen.getByTestId('sources')).getByRole('link', { name: 'tick_ref' }).getAttribute('href')).toBe('/modules/data/sources/tick_ref');
  });

  it.each([
    ['DISABLED', { obs: obs('DISABLED') }, '该模块在当前配置下未启用'],
    ['UNOBSERVED', { obs: { state: 'UNOBSERVED', sampled_us: null } }, '没有可用的观测手段'],
    ['ABSENT', { obs: undefined }, '此 qp-exec 未提供该模块的观测字段'],
  ])('keeps the qp-data drill-down link when the card is %s', async (state, over, quiet) => {
    await renderAt('/modules', { ...BASE_VIEWS, runtime_info: { ...RUNTIME, data: { ...RUNTIME.data, ...over } } });
    await waitReady('modules-core');
    const card = screen.getByTestId('module-qp-data');
    expect(card.getAttribute('data-obs')).toBe(state);
    expect(card.textContent).toContain(quiet);
    expect(within(card).getByTestId('link-data-module').getAttribute('href')).toBe('/modules/data');
  });

  it('routes /modules/data/sources/:id through the app router', async () => {
    await renderAt('/modules/data/sources/tick_ref');
    await waitReady('source-overview');
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('tick_ref');
    expect(screen.getByTestId('source-health').textContent).toContain('阻塞下单定价');
  });

  it('flags a BOOT_REFUSED qp-data and rolls the data config back in one click', async () => {
    const posted: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/config/state') {
        return Response.json({
          origin: 'tool',
          configured: true,
          result: { merged: false, base_sha256: 'a'.repeat(64), managed_sha256: '1'.repeat(64), data_config_sha256: null, rollback: { audit_id: 'cfg.1.0000abcd', action: 'APPLY' } },
        });
      }
      if (url === '/api/config/rollback') {
        posted.push({ url, body: JSON.parse(String(init?.body)) as Record<string, unknown> });
        return Response.json({ origin: 'tool', result: { ok: true, op: 'rollback', idempotent: false, audit_id: 'cfg.2.0000abcd', seq: '2', data_config_sha256: 'c'.repeat(64), restart_hint: 'data_restart' } });
      }
      return Response.json({}, { status: 404 });
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    const refused = {
      ...RUNTIME,
      children: [{ kind: 'data', name: 'qp-data', pid: null, proc_state: 'BACKOFF', started_us: null, last_exit_reason: 'rc=72' }],
    };
    await renderAt('/modules', { ...BASE_VIEWS, runtime_info: refused });
    const banner = await screen.findByTestId('data-boot-refused-banner');
    expect(banner.textContent).toContain('BOOT_REFUSED');
    expect(await screen.findByTestId('data-boot-refused-cell')).toBeTruthy();
    const btn = within(banner).getByTestId('data-boot-refused-rollback') as HTMLButtonElement;
    await waitFor(() => expect(btn.disabled).toBe(false));
    fireEvent.click(btn);
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]?.body).toMatchObject({ scope: 'data', expected: { base_sha256: 'a'.repeat(64), managed_sha256: '1'.repeat(64) } });
    expect(await within(banner).findByTestId('boot-refused-data-restart')).toBeTruthy();
  });
});

describe('/accounts and /accounts/:id', () => {
  it('lists accounts with gates, caps and labelled sub-ledger sums', async () => {
    await renderAt('/accounts');
    await waitReady('accounts-table');
    const table = frameOf('accounts-table');
    const row = within(table).getByRole('link', { name: 'acc1' }).closest('tr') as HTMLElement;
    expect(row.textContent).toContain('关闭');
    expect(row.textContent).toContain('900,719,925,474.0993');
    expect(row.textContent).toContain('5,000,000.00');
    expect(screen.getByTestId('account-caps').textContent).toContain('LIMIT');
  });

  it('shows the account detail with ledger, barriers (CLI only) and DRAINING-gated writes', async () => {
    await renderAt('/accounts/acc1');
    await waitReady('account-gate');
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('账户 acc1');
    await waitReady('ledger');
    const ledger = frameOf('ledger');
    expect(within(ledger).getByText('900,719,925,474.0993')).toBeTruthy();
    expect(within(ledger).getByText('−2.50')).toBeTruthy();
    expect(within(ledger).getByText('1,688.90')).toBeTruthy();
    await waitReady('account-barriers');
    expect(frameOf('account-barriers').querySelector('.qp-cli-code code')?.textContent).toContain('qp admin unfreeze --account acc1 --symbol 600519.SH');
    expect(frameOf('account-pauses').textContent).toContain('p-m1');
    expect(frameOf('account-pauses').textContent).toContain('p-sd');
    expect(frameOf('account-pauses').textContent).not.toContain('p-old');
    // DRAINING: freeze stays available, pause and the Tier A MANUAL resume are refused with a visible reason.
    await untilEntry('write-freeze', true);
    expect(writeEntry('write-pause').why).toBe('平台停机排空（DRAINING）中，禁止新建暂停（允许 freeze 或中止停机）');
    expect(writeEntry('resume-p-m1').why).toBe(DRAINING_ONLY);
    // The SHUTDOWN pause has no button at all: only the copy-only verify command.
    const cli = within(frameOf('account-pauses')).getByTestId('pause-cli');
    expect(cli.querySelector('.qp-cli-code code')?.textContent).toBe('qp admin shutdown-verify --pause-id p-sd --pause-ver 1 --reason "<reason>"');
  });

  it('an unknown (well-formed) account id renders a clean not-found state', async () => {
    await renderAt('/accounts/zzz');
    await waitFor(() => expect(screen.getByTestId('account-not-found')).toBeTruthy());
    expect(screen.getByRole('link', { name: /返回账户列表/ })).toBeTruthy();
  });

  it('a malformed account id is a route-level 404', async () => {
    await renderAt('/accounts/BAD!');
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('未找到页面');
  });
});

describe('/control', () => {
  it('shows pauses, barriers, lifecycle, long-op phases and audit; DRAINING gates the write entries (§4.6)', async () => {
    await renderAt('/control');
    await waitReady('pauses');
    const pauses = frameOf('pauses');
    const manual = within(pauses).getByText('p-m1').closest('tr') as HTMLElement;
    expect(within(manual).getByRole('button', { name: /预览解除/ })).toHaveProperty('disabled', true);
    const shutdown = within(pauses).getByText('p-sd').closest('tr') as HTMLElement;
    expect(within(shutdown).queryByRole('button')).toBeNull();
    expect(shutdown.textContent).toContain('仅主机 CLI');
    expect(within(pauses).getByText('p-old').closest('tr')?.textContent).toContain('RELEASED');

    // DRAINING: only shutdown-abort and (an account-scoped) freeze are open.
    await untilEntry('write-shutdown-abort', true);
    expect(writeEntry('write-pause').why).toBe('平台停机排空（DRAINING）中，禁止新建暂停（允许 freeze 或中止停机）');
    expect(writeEntry('write-shutdown').why).toBe(DRAINING_ONLY);
    expect(writeEntry('write-data-restart').why).toBe(DRAINING_ONLY);
    expect(writeEntry('write-freeze').why).toBe('冻结须先选择具体账户（不支持全局冻结）');
    fireEvent.change(screen.getByLabelText('暂停/冻结对象'), { target: { value: 'acc1' } });
    await untilEntry('write-freeze', true);
    expect(writeEntry('write-pause').enabled).toBe(false);

    await waitReady('operations');
    const op = within(frameOf('operations')).getByText('strat_switch').closest('li') as HTMLElement;
    const steps = Array.from(op.querySelectorAll('.qp-step')).map((s) => `${s.textContent}:${s.getAttribute('data-step')}`);
    expect(steps).toEqual(['FENCE:done', 'CANCEL:done', 'VERIFY:current', 'ACTIVATE:todo', 'SPAWN:todo']);
    const failed = within(frameOf('operations')).getByText('strat_stop').closest('li') as HTMLElement;
    expect(failed.querySelector('[data-step="failed"]')?.textContent).toBe('CANCEL');

    await waitReady('audit');
    expect(within(frameOf('audit')).getByText('9,007,199,254,740,993')).toBeTruthy();
    expect(frameOf('audit').querySelector('.qp-pager-note')?.textContent).toBe('最新页 · 随事件刷新');
    fireEvent.click(within(frameOf('audit')).getByRole('button', { name: /更早/ }));
    await waitFor(() => expect(within(frameOf('audit')).getByText('9,007,199,254,740,991')).toBeTruthy());
    expect(frameOf('audit').querySelector('.qp-pager-note')?.textContent).toMatch(/^时点快照/);
  });

  it('lists build jobs with their six-stage timeline and env refs', async () => {
    const seen: string[] = [];
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      seen.push(String(input));
      return String(input) === '/api/deploy/jobs' ? Response.json(JOBS) : Response.json({}, { status: 404 });
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    await renderAt('/control');
    await waitFor(() => expect(screen.getByTestId('deploy-jobs').querySelector('[aria-current="step"]')?.textContent).toBe('INSTALL'));
    const stages = Array.from(screen.getByTestId('deploy-jobs').querySelectorAll('.qp-step')).map((s) => s.textContent);
    expect(stages).toEqual(['RESOLVE', 'CREATE', 'INSTALL', 'SEAL_RUNTIME', 'DESCRIBE', 'PUBLISH']);
    expect(seen).toContain('/api/deploy/jobs');
    await waitReady('env-refs');
    expect(frameOf('env-refs').textContent).toContain('s1@4');
  });

  it('lifecycle DRAINING is marked on the shutdown timeline', async () => {
    await renderAt('/control');
    await waitReady('shutdown');
    expect(frameOf('shutdown').querySelector('[aria-current="step"]')?.textContent).toBe('DRAINING');
  });
});
