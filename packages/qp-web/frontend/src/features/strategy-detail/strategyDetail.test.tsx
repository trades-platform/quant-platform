import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import type { FetchLike } from '@/lib/api';
import { matchRoute } from '@/lib/domain';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';

import { StrategyDetailPage } from './StrategyDetailPage';

const H32 = 'a'.repeat(32);
const H64 = 'b'.repeat(64);
const P3 = '3'.repeat(64);
const P4 = '4'.repeat(64);
const B3 = 'c'.repeat(64);
const B4 = 'd'.repeat(64);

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

function meta(caps: readonly string[]) {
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

const ORDERS_KEY = 'activity?kind=orders&strategy_id=s1';
const TRADES_KEY = 'activity?kind=trades&strategy_id=s1';

const activityRow = (kind: string, id: string, ts: string, sid: string, symbol: string, summary: string) => ({
  kind,
  record_id: id,
  ts_us: ts,
  account_id: 'acc1',
  strategy_id: sid,
  book: 'main',
  generation: '3',
  target_id: '12',
  symbol,
  summary,
});

const gen = (g: string, state: string, params: string, book: string) => ({
  generation: g,
  state,
  entry_point: 'pkg.mod:Strategy',
  wheel_sha256: 'e'.repeat(64),
  env_id: 'f'.repeat(64),
  params_hash: params,
  book_cfg_hash: book,
  spec_hash: '9'.repeat(64),
  registered_us: '1000000000',
  promoted_us: null,
});

function fixture(catOver: Record<string, unknown> = {}): Record<string, unknown> {
  const cat = {
    strategy_id: 's1',
    desired_state: 'RUNNING',
    desired_ver: '9',
    cleared: true,
    active_generation: '3',
    latest_generation: '4',
    last_run: null,
    book_ver: '17',
    ...catOver,
  };
  return {
    'strategy_catalog?strategy_id=s1': { items: [cat] },
    strategy_sessions: {
      items: [
        {
          strategy_id: 's1',
          active_generation: '3',
          host_state: 'READY',
          last_hb_us: '1000000000',
          process: { proc_state: 'LIVE', pid: '4242', run_id: 'run-1' },
          plan_hash: '8'.repeat(64),
          plan_summary: { schedules: [{ id: 'open_rebal', at: '09:31:00' }], windows: [] },
          triggers: { dispatched: '5', missed_start: '0', missed_late: '0', halted: '0', skipped_windows: '0', max_delay_ms: '40', clock_suspect: false, last_callback: null, last_callback_ms: null },
          current_targets: [{ book: 'main', generation: '3', target_id: '12', state: 'WORKING', state_ver: '2', blocked: [] }],
        },
      ],
    },
    'strategy_generations?strategy_id=s1': { strategy_id: 's1', items: [gen('4', 'REGISTERED', P4, B4), gen('3', 'ACTIVE', P3, B3)], next_before: null },
    [`config_blob?kind=PARAMS&sha256=${P3}`]: { kind: 'PARAMS', sha256: P3, body: '{"lots": 9007199254740993, "mode": "a"}', created_us: '1' },
    [`config_blob?kind=PARAMS&sha256=${P4}`]: { kind: 'PARAMS', sha256: P4, body: '{"lots": 9007199254740992, "mode": "a"}', created_us: '1' },
    [`config_blob?kind=BOOK_CONFIG&sha256=${B3}`]: { kind: 'BOOK_CONFIG', sha256: B3, body: '{"main": {"cap_e4": "100"}}', created_us: '1' },
    [`config_blob?kind=BOOK_CONFIG&sha256=${B4}`]: { kind: 'BOOK_CONFIG', sha256: B4, body: '{"main": {"cap_e4": "100"}}', created_us: '1' },
    runtime_info: {
      boot_seq: '7',
      exec_state: 'READY',
      truncated: false,
      lifecycle: { state: 'RUNNING', shutdown_attempt: null, phase: null, open_orders_left: null },
      sessions: [],
      actors: [],
      children: [{ kind: 'strategy', name: 's1', pid: '4242', proc_state: 'LIVE', started_us: '1', last_exit_reason: 'SIGKILL' }],
    },
    risk_and_queues: {
      pauses: [{ pause_id: 'p-9', scope_key: 'STRATEGY:s1', kind: 'EMERGENCY', pause_ver: '2', state: 'ACTIVE', reason: 'risk', created_us: '1' }],
    },
    'operations?active_only=true': { items: [] },
    operations: {
      items: [{ operation_id: 'op-7', action: 'strat_start', scope_key: 'STRATEGY:s1', strategy_id: 's1', state: 'SUCCEEDED', phase: 'LIVE', reason: null, created_us: '1', updated_us: '2' }],
    },
    'ledger_detail?strategy_id=s1': {
      cash_rows: [
        {
          account_id: 'acc1', strategy_id: 's1', book: 'main', budget_cap_e4: '90071992547409930000', settled_cash_e4: '1234567', reserved_cash_e4: '10000',
          pending_fill_cash_e4: '0', fee_est_e4: '5', commission_obs_e4: '0', commission_obs_missing_cnt: '0', fee_settled_e4: '0', fee_adj_e4: '0', realized_pnl_e4: '-25000',
        },
      ],
      position_rows: [],
      direction_locks: [],
      unallocated: [],
    },
    'open_intents?account_id=acc1': {
      items: [
        { cid: 'c-1', account_id: 'acc1', strategy_id: 's1', book: 'main', generation: '3', target_id: '12', symbol: '600000.SH', biz: 'BUY', side: 'BUY', qty: '100', filled_qty: '0', price_e4: '105000', dispatch_state: 'ACKED', gateway_state: 'ACCEPTED', cancel_state: 'NONE', created_us: '1' },
        { cid: 'c-2', account_id: 'acc1', strategy_id: 'other', book: 'main', generation: '1', target_id: '1', symbol: '600000.SH', biz: 'SELL', side: 'SELL', qty: '1', filled_qty: '0', price_e4: '1', dispatch_state: 'ACKED', gateway_state: 'ACCEPTED', cancel_state: 'NONE', created_us: '1' },
      ],
    },
    barriers: { barriers: [{ barrier_id: '5', account_id: 'acc1', scope_level: 'ACCOUNT', symbol: null, reason: 'RECON', state: 'MANUAL_HOLD', state_ver: '1', created_us: '1' }] },
    [ORDERS_KEY]: {
      items: [
        activityRow('orders', 'c-1', '1000000300', 's1', '600000.SH', 'BUY 100@105000 ACKED'),
        activityRow('orders', 'c-9', '1000000400', 'other', '600000.SH', 'SELL 1@10000 ACKED'),
        activityRow('orders', 'c-0', '1000000100', 's1', '600001.SH', 'legacy free text'),
      ],
      next_before: null,
    },
    [TRADES_KEY]: { items: [activityRow('trades', 't1', '1000000350', 's1', '600000.SH', 'BUY 100@104900')], next_before: null },
    'audit_tail?scope=STRATEGY%3As1': {
      items: [{ audit_id: '31', ts_us: '1000000000', action: 'strat_start', scope_key: 'STRATEGY:s1', result_code: 'OK', os_user: 'op', peer_pid: null, request_key: 'web.k' }],
    },
  };
}

interface Post {
  readonly url: string;
  readonly body: { request_key: string; scope_key: string; params: Record<string, unknown> };
}

function harness(views: Record<string, unknown>, caps: readonly string[]) {
  const posts: Post[] = [];
  const es = new FakeEventSource();
  const fetchMock = vi.fn<FetchLike>(async (input, init) => {
    const url = String(input);
    if (url === '/api/meta') return json(meta(caps));
    if (url === '/api/subscriptions') {
      const b = JSON.parse(String(init?.body)) as { rev: string; keys: string[] };
      return json({ rev: b.rev, keys_accepted: String(b.keys.length) });
    }
    if (url.startsWith('/api/actions/')) {
      posts.push({ url, body: JSON.parse(String(init?.body)) as Post['body'] });
      return json({ origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: 'op-sw', audit_id: '40' } });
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

/** Same id grammar and `@` alias as the app router (MatchedPage); also exposes `?search` for tab assertions. */
function Routed() {
  const loc = useLocation();
  const m = matchRoute(loc.pathname);
  return (
    <>
      <output data-testid="location-search">{loc.search}</output>
      {m.name === 'strategy' ? <StrategyDetailPage strategyId={m.params.strategyId} /> : <h1>未找到页面</h1>}
    </>
  );
}

async function mount(path: string, views: Record<string, unknown>, caps: readonly string[] = ['scoped_writes', 'switch_cas']) {
  const h = harness(views, caps);
  render(
    <RealtimeProvider engine={h.engine}>
      <MemoryRouter initialEntries={[path]}>
        <Routed />
      </MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await Promise.resolve();
    h.es.emit('hello', { client_id: 'c1', web_instance: H32, build_id: H64, cache_epoch: '1', boot_seq: '7', web_now_us: '1000000000', exec_fresh_us: '999900000' });
  });
  return h;
}

const sections = () => [...document.querySelectorAll('[data-section]')].map((s) => s.getAttribute('data-section'));
const section = (id: string) => document.querySelector<HTMLElement>(`[data-section="${id}"]`) as HTMLElement;
const tabOf = (name: string) => screen.getByTestId(`strategy-tab-${name}`);
const selectTab = (name: string) => fireEvent.mouseDown(tabOf(name), { button: 0 });
const search = () => screen.getByTestId('location-search').textContent;

describe('/strategies/:id detail', () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  it.each(['/strategies/s1', '/strategies/@s1'])('%s shows the pinned header and the overview, then each tab', async (path) => {
    const h = await mount(path, fixture());
    expect(screen.getAllByRole('heading', { level: 1 }).map((x) => x.textContent)).toEqual(['策略 s1']);
    // Pinned header + overview only: the other tabs are not rendered until selected.
    await waitFor(() => expect(sections()).toEqual(['header', 'overview']), { timeout: 3000 });
    const header = section('header');
    expect(within(header).getByTestId('strategy-id').textContent).toBe('s1');
    await waitFor(() => expect(within(header).getByTestId('strategy-active-gen').textContent).toBe('激活代次 #3（最新 #4）'), { timeout: 3000 });
    expect(within(header).queryByTestId('btn-start')).toBeNull();
    await waitFor(() => expect((screen.getByTestId('btn-stop') as HTMLButtonElement).disabled).toBe(false), { timeout: 3000 });
    expect(screen.getByTestId('btn-stop').getAttribute('data-tier')).toBe('B');
    expect(screen.getByTestId('btn-pause').getAttribute('data-tier')).toBe('C');
    expect(within(header).getByTestId('link-deploy').getAttribute('href')).toBe('/strategies/s1/deploy');
    expect(header.textContent).not.toContain('STRATEGY:s1');

    // Overview: trading state and why it is not normal, money and P&L, then the newest orders and fills.
    const overview = section('overview');
    expect(within(overview).queryByLabelText('最新目标')).toBeNull();
    await waitFor(() => expect(within(overview).getByLabelText('交易状态').textContent).toContain('已暂停（1）'), { timeout: 3000 });
    expect(within(overview).getByTestId('overview-issues').textContent).toContain('紧急暂停 p-9：risk');
    expect(within(overview).getByTestId('overview-issues').textContent).toContain('最近退出原因：SIGKILL');
    expect(within(overview).getByText('qp admin resume', { exact: false })).toBeTruthy();
    const money = within(overview).getByTestId('overview-money');
    await waitFor(() => expect(money.textContent).toContain('123.4567'), { timeout: 3000 });
    const pnl = within(money).getByTestId('metric-realized-pnl').querySelector('.qp-num') as HTMLElement;
    expect([pnl.getAttribute('data-raw'), pnl.getAttribute('data-dir')]).toEqual(['-25000', 'down']);
    expect(within(money).getByTestId('metric-unrealized-pnl').textContent).toContain('后端视图暂未提供');
    expect(within(money).getByTestId('metric-position-cost').textContent).toContain('持仓 0 只');
    const recent = within(overview).getByRole('table', { name: '最近委托与成交' });
    await waitFor(() => expect(within(recent).getAllByRole('row')).toHaveLength(4), { timeout: 3000 });
    const recentRows = within(recent).getAllByRole('row').slice(1).map((r) => r.textContent ?? '');
    expect(recentRows[0]).toContain('成交');
    expect(recentRows[0]).toContain('已成交');
    expect(recentRows[1]).toContain('委托');
    expect(recentRows[1]).toContain('10.50');
    expect(recentRows[2]).toContain('legacy free text');
    expect(recent.textContent).not.toContain('c-9');

    const tabs = screen.getAllByRole('tab');
    expect(tabs.map((t) => [t.textContent, t.getAttribute('aria-selected')])).toEqual([
      ['概览', 'true'],
      ['目标与交易', 'false'],
      ['版本', 'false'],
      ['运行与审计', 'false'],
    ]);
    expect(screen.getByRole('tabpanel').contains(overview)).toBe(true);

    // Targets: this strategy's orders and fills, exact E4 money and this strategy's intents only.
    selectTab('targets');
    expect(search()).toBe('?tab=targets');
    expect(sections()).toEqual(['header', 'targets']);
    const targets = section('targets');
    const orders = within(targets).getByTestId('strategy-orders');
    expect(orders.getAttribute('data-view-key')).toBe(ORDERS_KEY);
    await waitFor(() => expect(within(orders).getAllByRole('row')).toHaveLength(3), { timeout: 3000 });
    expect(orders.textContent).toContain('600000.SH');
    expect(orders.textContent).toContain('ACKED');
    expect(orders.textContent).not.toContain('SELL');
    const fills = within(targets).getByTestId('strategy-fills');
    expect(within(fills).getAllByRole('row')).toHaveLength(2);
    expect(fills.textContent).toContain('10.49');
    await waitFor(() => expect(within(targets).getByText('c-1')).toBeTruthy(), { timeout: 3000 });
    expect(within(targets).queryByText('c-2')).toBeNull();
    expect(targets.querySelector('[data-raw="90071992547409930000"]')).not.toBeNull();

    // Versions: lossless params diff between #3 (active) and #4.
    selectTab('versions');
    await screen.findAllByText('pkg.mod:Strategy', {}, { timeout: 3000 });
    const counts = await screen.findByTestId('diff-params-counts', {}, { timeout: 3000 });
    expect(counts.textContent).toBe('新增 0 · 删除 0 · 变更 1 · 未变 1');
    expect(screen.getByTestId('diff-params').textContent).toContain('9007199254740993');
    expect((await screen.findByTestId('diff-book_config-counts')).textContent).toBe('新增 0 · 删除 0 · 变更 0 · 未变 1');

    // Runtime: catalog sample line, trigger plan, child process, guards (barriers, audit, crash-log note).
    selectTab('runtime');
    expect(search()).toBe('?tab=runtime');
    expect(sections()).toEqual(['header', 'run', 'guards']);
    expect(screen.getByTestId('catalog-sample').textContent).toContain('STRATEGY:s1');
    expect(within(screen.getByTestId('trigger-plan')).getByText('open_rebal')).toBeTruthy();
    expect(screen.getByTestId('child-proc').textContent).toContain('SIGKILL');
    const guards = section('guards');
    await waitFor(() => expect(within(guards).getAllByText('人工锁门').length).toBeGreaterThan(0), { timeout: 3000 });
    expect(within(guards).getByText('web.k')).toBeTruthy();
    expect(screen.getByTestId('crash-log-note').textContent).toContain('崩溃日志');
    // The header and its actions stay available on every tab.
    expect(screen.getByTestId('btn-stop')).toBeTruthy();

    selectTab('overview');
    expect(search()).toBe('');
    expect(sections()).toEqual(['header', 'overview']);
    h.engine.stop();
  });

  it.each([
    ['?tab=versions', 'versions', 'generations'],
    ['?tab=runtime', 'runtime', 'run'],
    ['?tab=bogus', 'overview', 'overview'],
    ['?tab=', 'overview', 'overview'],
  ])('deep link %s opens the %s tab', async (query, tab, first) => {
    const h = await mount(`/strategies/s1${query}`, fixture());
    await waitFor(() => expect(sections()[1]).toBe(first), { timeout: 3000 });
    expect(tabOf(tab).getAttribute('aria-selected')).toBe('true');
    h.engine.stop();
  });

  it('moves between tabs with the arrow keys', async () => {
    const h = await mount('/strategies/s1', fixture());
    await waitFor(() => expect(sections()).toEqual(['header', 'overview']), { timeout: 3000 });
    act(() => tabOf('overview').focus());
    fireEvent.keyDown(tabOf('overview'), { key: 'ArrowRight' });
    await waitFor(() => expect(tabOf('targets').getAttribute('aria-selected')).toBe('true'));
    expect(document.activeElement).toBe(tabOf('targets'));
    expect(search()).toBe('?tab=targets');
    h.engine.stop();
  });

  it('jumps from the overview to the targets tab', async () => {
    const h = await mount('/strategies/s1', fixture());
    fireEvent.click(await screen.findByTestId('goto-targets', {}, { timeout: 3000 }));
    expect(search()).toBe('?tab=targets');
    expect(sections()).toEqual(['header', 'targets']);
    h.engine.stop();
  });

  it('shows empty order and fill states when the strategy has not traded', async () => {
    const views = { ...fixture(), [ORDERS_KEY]: { items: [], next_before: null }, [TRADES_KEY]: { items: [], next_before: null } };
    const h = await mount('/strategies/s1', views);
    const recent = await screen.findByRole('table', { name: '最近委托与成交' }, { timeout: 3000 });
    await waitFor(() => expect(recent.textContent).toContain('本策略暂无委托或成交'), { timeout: 3000 });
    selectTab('targets');
    await waitFor(() => expect(screen.getByTestId('strategy-orders').textContent).toContain('本策略暂无委托记录'), { timeout: 3000 });
    expect(screen.getByTestId('strategy-fills').textContent).toContain('本策略暂无成交记录');
    h.engine.stop();
  });

  it('shows a clean not-found view once the live catalog proves the strategy is absent', async () => {
    const views = { ...fixture(), 'strategy_catalog?strategy_id=s1': { items: [] } };
    const h = await mount('/strategies/s1', views);
    await screen.findByTestId('strategy-not-found', {}, { timeout: 3000 });
    expect(screen.getAllByRole('heading', { level: 1 }).map((x) => x.textContent)).toEqual(['未找到策略']);
    expect(document.querySelector('[data-section]')).toBeNull();
    h.engine.stop();
  });

  it('gates strat-switch on the switch_cas capability and pins CAS fields from the visible catalog row', async () => {
    const h = await mount('/strategies/s1?tab=versions', fixture(), ['scoped_writes']);
    const why = await screen.findByTestId('why-switch-4', {}, { timeout: 3000 });
    await waitFor(() => expect(why.textContent).toContain('switch_cas'), { timeout: 3000 });
    expect((screen.getByTestId('btn-switch-4') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByTestId('btn-switch-3')).toBeNull();
    h.engine.stop();
  });

  it('blocks strat-switch when book_ver is missing for an active strategy', async () => {
    const h = await mount('/strategies/s1?tab=versions', fixture({ book_ver: null }));
    await waitFor(() => expect(screen.getByTestId('why-switch-4').textContent).toContain('缺 book_ver'), { timeout: 3000 });
    h.engine.stop();
  });

  it('sends strat-switch with the frozen request key and the exact CAS pins after Tier A confirmation', async () => {
    const h = await mount('/strategies/s1?tab=versions', fixture());
    const btn = (await screen.findByTestId('btn-switch-4', {}, { timeout: 3000 })) as HTMLButtonElement;
    await waitFor(() => expect(btn.disabled).toBe(false), { timeout: 3000 });
    fireEvent.click(btn);

    const dialog = screen.getByTestId('confirm-switch');
    expect(dialog.getAttribute('data-tier')).toBe('A');
    const pin = (k: string) => dialog.querySelector(`[data-pin="${k}"]`)?.textContent;
    expect(pin('expected_active_generation')).toBe('3');
    expect(pin('expected_book_ver')).toBe('17');
    expect(pin('target_generation')).toBe('4');
    const shownKey = pin('request_key') ?? '';
    expect(shownKey).toMatch(/^web\./);

    const submit = within(dialog).getByTestId('confirm-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.click(within(dialog).getByTestId('confirm-ack'));
    fireEvent.click(submit);

    const result = await screen.findByTestId('write-result', {}, { timeout: 3000 });
    expect(result.getAttribute('data-outcome')).toBe('EXECUTED');
    expect(result.textContent).toContain('op-sw');
    expect(h.posts).toHaveLength(1);
    expect(h.posts[0]?.url).toBe('/api/actions/strat-switch');
    expect(h.posts[0]?.body).toMatchObject({
      request_key: shownKey,
      scope_key: 'STRATEGY:s1',
      params: { strategy_id: 's1', target_generation: '4', expected_active_generation: '3', expected_book_ver: '17' },
    });
    h.engine.stop();
  });
});
