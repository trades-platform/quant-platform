// Source-page manual maintenance (data_maint, Tier B) and the maintenance log with per-day detail.

import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useParams } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createHarness, json, renderLive, untilReady, type Harness } from '@/components/domain/writes.testkit';
import { makeMeta } from '@/components/domain/writes.testkit';

import { DataModulePage } from './DataModulePage';
import { DataSourcePage } from './DataSourcePage';

const OP_A = `dm-${'a'.repeat(24)}`;
const OP_B = `dm-${'b'.repeat(24)}`;
const CAPS = ['scoped_writes', 'resume_preview', 'audit_receipt', 'data_maint'];

function runtime(over: Record<string, unknown> = {}) {
  return {
    lifecycle: { state: 'RUNNING', shutdown_attempt: '0', phase: null, open_orders_left: '0' },
    truncated: false,
    children: [],
    data: {
      obs: { state: 'OK', sampled_us: '1' },
      proc_state: 'LIVE',
      run_id: '7:3',
      feed_addr: '127.0.0.1:9100',
      feed_instance: 'qpd-1',
      maint_ops: ['PREFETCH', 'VERIFY'],
      sources: [
        { source_id: 'tickflow_cn', role: 'SIGNAL', status: 'OK', lag_ms: '1', last_recv_us: '1' },
        { source_id: 'qmt_qpd', role: 'SIGNAL', status: 'OK', lag_ms: '1', last_recv_us: '1' },
      ],
      ...over,
    },
  };
}

const brief = (opId: string, sourceId: string, over: Record<string, unknown> = {}) => ({
  op_id: opId,
  op: 'VERIFY',
  source_id: sourceId,
  symbol: '600519.SH',
  period: '5m',
  adjust_mode: 'NONE',
  start_day: '20261214',
  end_day: '20261215',
  state: 'SUCCEEDED',
  summary: 'VERIFY d=2 m=1 c=1 u=0 x=0',
  started_us: '1',
  finished_us: '2',
  ...over,
});

function summary(over: Record<string, unknown> = {}) {
  return {
    origin: 'data',
    feed_instance: 'qpd-1',
    run_id: '7:3',
    as_of_us: '5',
    generation: { day: '20261218', rolls: '0' },
    request: {},
    body: {
      feed_instance: 'qpd-1',
      run_id: '7:3',
      day: '20261218',
      bound_signal_source: 'tickflow_cn',
      sources: [
        { source_id: 'tickflow_cn', role: 'SIGNAL', bound_signal: true, fallback: false, caps: { heavy_gate: false, supported_adjust_modes: ['FRONT_RATIO', 'NONE'] } },
        { source_id: 'qmt_qpd', role: 'SIGNAL', bound_signal: false, fallback: true, caps: { heavy_gate: true, supported_adjust_modes: ['NONE'] } },
      ],
      maint_ops: ['PREFETCH', 'VERIFY'],
      maint_active: null,
      maint_recent: [],
      ...over,
    },
  };
}

const longOp = (id: string, state: string, phase: string, reason: string | null = null) => ({
  operation_id: id,
  action: 'data_maint',
  scope_key: 'GLOBAL',
  strategy_id: null,
  state,
  phase,
  reason,
  created_us: '1',
  updated_us: id === OP_A ? '3' : '2',
});

const RESULT = {
  op_id: OP_A,
  op: 'VERIFY',
  state: 'SUCCEEDED',
  source_id: 'tickflow_cn',
  symbol: '600519.SH',
  period: '5m',
  adjust_mode: 'NONE',
  start_day: '20261214',
  end_day: '20261215',
  anchor_day: null,
  days: [
    { day: '20261214', outcome: 'MATCH', code: null, cached_digest: '0'.repeat(16), upstream_digest: '0'.repeat(16), rows: '48' },
    { day: '20261215', outcome: 'CONFLICT', code: null, cached_digest: '1'.repeat(16), upstream_digest: '2'.repeat(16), rows: '48' },
  ],
  counts: { match: '1', conflict: '1', uncached: '0', loaded: '0', already: '0', not_cached_guard: '0', unavailable: '0' },
  code: null,
  summary: 'VERIFY d=2 m=1 c=1 u=0 x=0',
  started_us: '1',
  finished_us: '2',
};

interface Setup {
  readonly summaryReply?: () => Response;
  readonly ops?: unknown[];
  readonly ri?: unknown;
  readonly maintReply?: () => Response;
}

function harness({ summaryReply, ops = [], ri = runtime(), maintReply }: Setup = {}): Harness {
  return createHarness({
    meta: makeMeta({ capabilities: CAPS }),
    views: { runtime_info: ri, operations: { items: ops }, data_subscribers: { items: [], next_cursor: null } },
    onGet: (url) => {
      if (url === '/api/data/inspect/summary') return summaryReply ? summaryReply() : json(summary());
      if (url === `/api/data/inspect/maint/${OP_A}`) {
        return maintReply ? maintReply() : json({ ...summary(), request: { op_id: OP_A }, body: RESULT });
      }
      if (url === '/api/web/settings') return json({ origin: 'web', code: 'E_NOT_FOUND' }, 404);
      return null;
    },
  });
}

function SourceRoute() {
  const { sid = '' } = useParams();
  return <DataSourcePage sourceId={sid} />;
}

async function open(h: Harness, path: string) {
  await renderLive(
    h,
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/modules/data" element={<DataModulePage />} />
        <Route path="/modules/data/sources/:sid" element={<SourceRoute />} />
      </Routes>
    </MemoryRouter>,
  );
  await untilReady(h, 'runtime_info');
  await untilReady(h, 'operations');
}

const gateOf = () => screen.getByTestId('write-data-maint');
const whyOf = () => screen.queryByTestId('write-data-maint-why')?.textContent ?? null;

function fill(f: { op?: string; symbol?: string; period?: string; adjust?: string; start?: string; end?: string }) {
  if (f.op) fireEvent.change(screen.getByLabelText('操作'), { target: { value: f.op } });
  if (f.symbol) fireEvent.change(screen.getByLabelText('标的'), { target: { value: f.symbol } });
  if (f.period) fireEvent.change(screen.getByLabelText('周期'), { target: { value: f.period } });
  if (f.adjust) fireEvent.change(screen.getByLabelText('复权'), { target: { value: f.adjust } });
  if (f.start) fireEvent.change(screen.getByLabelText('起始日'), { target: { value: f.start } });
  if (f.end) fireEvent.change(screen.getByLabelText(/截止日/), { target: { value: f.end } });
}

const summaryGets = (h: Harness) => h.gets.filter((g) => g === '/api/data/inspect/summary').length;

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('source page manual maintenance', () => {
  it('reviews a pinned PREFETCH FRONT_RATIO with its impact and sends exactly the reviewed params once', async () => {
    const h = harness();
    h.onPost = () => json({ origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: OP_A, audit_id: '9' } });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-panel').getAttribute('data-area')).toBe('enabled'));
    expect(screen.getByTestId('data-maint-panel').textContent).toContain('绑定 SIGNAL 源 tickflow_cn');
    fill({ op: 'PREFETCH', symbol: '600519.SH', period: '5m', adjust: 'FRONT_RATIO', start: '2026-12-01', end: '2026-12-15' });
    await waitFor(() => expect(gateOf().getAttribute('data-write-gate')).toBe('enabled'));
    fireEvent.click(within(gateOf()).getByRole('button'));

    const dialog = await screen.findByTestId('confirm-data-maint');
    const impact = within(dialog).getByTestId('data-maint-impact').textContent ?? '';
    expect(impact).toContain('不发 GAP / SOURCE_CHANGED / feed_changed');
    expect(impact).toContain('不加入次日自动预热');
    expect(impact).toContain('FRONT_RATIO：首次核验可能多 1 次前一交易日收盘查询');
    const pin = (k: string) => dialog.querySelector(`[data-pin="${k}"]`)?.textContent;
    expect([pin('run_id'), pin('feed_instance'), pin('range'), pin('估算行数')]).toEqual(['7:3', 'qpd-1', '20261201 – 20261215', '≤ 720']);

    const submit = within(dialog).getByTestId('confirm-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true); // reason required
    fireEvent.change(within(dialog).getByLabelText(/原因/), { target: { value: 'prewarm' } });
    await waitFor(() => expect(submit.disabled).toBe(false));
    const before = summaryGets(h);
    fireEvent.click(submit);
    const res = await screen.findByTestId('confirm-result');
    expect(res.getAttribute('data-outcome')).toBe('EXECUTED');

    const writes = h.posts.filter((p) => p.url === '/api/actions/data-maint');
    expect(writes).toHaveLength(1);
    expect(writes[0]?.body['scope_key']).toBe('GLOBAL');
    expect(writes[0]?.body['params']).toEqual({
      run_id: '7:3',
      feed_instance: 'qpd-1',
      op: 'PREFETCH',
      source_id: 'tickflow_cn',
      symbol: '600519.SH',
      period: '5m',
      adjust_mode: 'FRONT_RATIO',
      start_day: '20261201',
      end_day: '20261215',
      reason: 'prewarm',
    });
    expect(screen.getByTestId('data-maint-accepted').textContent).toContain(OP_A);
    await waitFor(() => expect(summaryGets(h)).toBeGreaterThan(before));
  });

  it('disables the whole area on a source that is not the bound SIGNAL source', async () => {
    const h = harness();
    await open(h, '/modules/data/sources/qmt_qpd?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-area-block').textContent).toBe('只能维护当前绑定的 SIGNAL 源（当前绑定：tickflow_cn）'));
    expect((screen.getByTestId('data-maint-form') as HTMLFieldSetElement).disabled).toBe(true);
    expect(gateOf().getAttribute('data-write-gate')).toBe('disabled');
  });

  it('re-reads a transiently refused summary (503 E_VIEW_PENDING) after Retry-After', async () => {
    let n = 0;
    const h = harness({
      summaryReply: () => {
        n += 1;
        return n === 1
          ? new Response(JSON.stringify({ origin: 'web', forwarded: false, code: 'E_VIEW_PENDING' }), { status: 503, headers: { 'retry-after': '0' } })
          : json(summary());
      },
    });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-panel').getAttribute('data-area')).toBe('enabled'));
    expect(summaryGets(h)).toBe(2);
  });

  it('disables the area when the bound source cannot be proven (summary unavailable)', async () => {
    const h = harness({ summaryReply: () => json({ origin: 'web', forwarded: false, code: 'E_DATA_UNAVAILABLE' }, 503) });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-area-block').textContent).toContain('检视摘要不可用：E_DATA_UNAVAILABLE'));
    expect((screen.getByTestId('data-maint-form') as HTMLFieldSetElement).disabled).toBe(true);
  });

  it('explains every precondition next to the review button', async () => {
    const h = harness();
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-panel').getAttribute('data-area')).toBe('enabled'));
    fill({ symbol: '600519', start: '2026-12-01', end: '2026-12-15' });
    await waitFor(() => expect(whyOf()).toContain('标的须为 6 位代码'));
    fill({ symbol: '600519.SH', period: '5m', start: '2026-10-01' });
    await waitFor(() => expect(whyOf()).toBe('5m 单次最多 31 个自然日（当前 76 天）'));
    fill({ period: '1d', start: '2026-12-16', end: '2026-12-15' });
    await waitFor(() => expect(whyOf()).toBe('起始日不能晚于截止日'));
    fill({ start: '2026-12-01', end: '2026-12-18' });
    await waitFor(() => expect(whyOf()).toContain('截止日须早于 qp-data 读锚日 20261218'));
    fill({ end: '2026-12-17' });
    await waitFor(() => expect(gateOf().getAttribute('data-write-gate')).toBe('enabled'));
  });

  it.each([
    ['another qp-data instance', { ri: runtime({ feed_instance: 'qpd-2' }) }, '检视摘要与运行信息不是同一个 qp-data 实例'],
    ['no maintenance ops declared', { ri: runtime({ maint_ops: [] }) }, '此 qp-data 未声明维护操作 VERIFY'],
    ['an operation in flight', { ops: [longOp(OP_A, 'RUNNING', 'DATA_RUNNING')] }, `已有进行中的维护 ${OP_A}`],
    ['DRAINING', { ri: { ...runtime(), lifecycle: { state: 'DRAINING', shutdown_attempt: '1', phase: null, open_orders_left: '0' } } }, 'DRAINING'],
  ])('refuses with %s', async (_name, setup, why) => {
    const h = harness(setup);
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-panel').getAttribute('data-area')).toBe('enabled'));
    fill({ symbol: '600519.SH', start: '2026-12-01', end: '2026-12-15' });
    await waitFor(() => expect(whyOf()).toContain(why));
  });

  it('needs the data_maint capability', async () => {
    const h = harness();
    h.meta = makeMeta({ capabilities: ['scoped_writes', 'audit_receipt'] });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    fill({ symbol: '600519.SH', start: '2026-12-01', end: '2026-12-15' });
    await waitFor(() => expect(whyOf()).toBe('此 qp-exec 未声明能力 data_maint，请改用主机 CLI'));
  });

  async function review(h: Harness) {
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    await waitFor(() => expect(screen.getByTestId('data-maint-panel').getAttribute('data-area')).toBe('enabled'));
    fill({ symbol: '600519.SH', start: '2026-12-01', end: '2026-12-15' });
    await waitFor(() => expect(gateOf().getAttribute('data-write-gate')).toBe('enabled'));
    fireEvent.click(within(gateOf()).getByRole('button'));
    const dialog = await screen.findByTestId('confirm-data-maint');
    fireEvent.change(within(dialog).getByLabelText(/原因/), { target: { value: 'cache-check' } });
    return dialog;
  }

  it('a local 429 E_RATE is REJECTED (nothing sent), never UNKNOWN', async () => {
    const h = harness();
    h.onPost = () => json({ origin: 'web', forwarded: false, code: 'E_RATE' }, 429);
    const dialog = await review(h);
    const submit = within(dialog).getByTestId('confirm-submit') as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    const res = await screen.findByTestId('confirm-result');
    expect(res.getAttribute('data-outcome')).toBe('REJECTED');
    expect(res.textContent).toContain('请求过于频繁');
  });

  it('a qp-data instance change while reviewing voids the confirmation', async () => {
    const h = harness();
    const dialog = await review(h);
    const submit = within(dialog).getByTestId('confirm-submit') as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    h.views['runtime_info'] = runtime({ run_id: '7:4', feed_instance: 'qpd-2' });
    act(() => h.engine.refetch(['runtime_info']));
    await waitFor(() => expect(submit.disabled).toBe(true));
    expect(dialog.textContent).toContain('qp-data 实例已变化');
    expect(h.posts.filter((p) => p.url === '/api/actions/data-maint')).toHaveLength(0);
  });
});

describe('maintenance log', () => {
  const ops = [longOp(OP_A, 'SUCCEEDED', 'DATA_RUNNING', 'VERIFY d=2 m=1 c=1 u=0 x=0'), longOp(OP_B, 'FAILED', 'DATA_RUNNING', 'DATA_RESTARTED')];

  it('lists the source operations, opens the per-day detail and offers data_restart on conflicts', async () => {
    const h = harness({ ops, summaryReply: () => json(summary({ maint_recent: [brief(OP_A, 'tickflow_cn')] })) });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    const log = await screen.findByTestId('source-maint');
    await waitFor(() => expect(log.textContent).toContain('tickflow_cn · 600519.SH 5m NONE'));
    expect(within(log).queryByTestId(`maint-detail-${OP_B}`)).toBeNull();
    expect(screen.getByTestId('source-maint-unattributed').textContent).toContain('另有 1 条');

    fireEvent.click(within(log).getByTestId(`maint-detail-${OP_A}`));
    const detail = await screen.findByTestId('data-maint-detail');
    await waitFor(() => expect(detail.getAttribute('data-phase')).toBe('ok'));
    expect(h.gets).toContain(`/api/data/inspect/maint/${OP_A}`);
    expect(screen.getByTestId('data-maint-counts').textContent).toBe('MATCH 1CONFLICT 1');
    expect(detail.textContent).toContain('1'.repeat(16));
    const conflict = screen.getByTestId('data-maint-conflict');
    expect(conflict.textContent).toContain('采纳修订的唯一方式是重启 qp-data');
    expect(within(conflict).getByTestId('write-data-restart-maint')).toBeTruthy();
  });

  it('says when qp-data no longer keeps the detail', async () => {
    const h = harness({
      ops,
      summaryReply: () => json(summary({ maint_recent: [brief(OP_A, 'tickflow_cn')] })),
      maintReply: () => json({ origin: 'data', code: 'E_NOT_FOUND', detail: 'gone' }, 404),
    });
    await open(h, '/modules/data/sources/tickflow_cn?tab=ops');
    const log = await screen.findByTestId('source-maint');
    await waitFor(() => expect(within(log).getByTestId(`maint-detail-${OP_A}`)).toBeTruthy());
    fireEvent.click(within(log).getByTestId(`maint-detail-${OP_A}`));
    expect((await screen.findByTestId('data-maint-detail-error')).textContent).toContain('qp-data 未保留该操作的明细');
  });

  it('/modules/data lists every data_maint operation, attributed or not', async () => {
    const h = harness({ ops, summaryReply: () => json(summary({ maint_recent: [brief(OP_A, 'tickflow_cn')] })) });
    await open(h, '/modules/data');
    const log = await screen.findByTestId('maint-log');
    await waitFor(() => expect(within(log).getByTestId(`maint-detail-${OP_B}`)).toBeTruthy());
    expect(within(log).getByTestId(`maint-detail-${OP_A}`)).toBeTruthy();
    expect(log.textContent).toContain('FAILED · DATA_RESTARTED');
    expect(screen.queryByTestId('planned-maint-log')).toBeNull();
  });
});
