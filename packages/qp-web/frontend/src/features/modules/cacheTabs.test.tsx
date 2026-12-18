// Source-page cache tabs: history inventory (filters, cursor pages, digest-only series), series day blocks, cached
// rows (cache-direct, days[] states, minute/1d limits), Live(D) with publish_seq, staging and prefixes, deep links.

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useParams } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import { fixtureEngine, FX_NOW_US } from '@/test/fixtureEngine';

import { DataSourcePage } from './DataSourcePage';
import { barRow, historyRow, inspectEnvelope, rowsView, seriesPage, summaryEnvelope } from './inspect.testkit';

const T = FX_NOW_US;
const VIEWS = {
  runtime_info: {
    lifecycle: { state: 'RUNNING', shutdown_attempt: '0', phase: null, open_orders_left: '0' },
    truncated: false,
    children: [],
    data: {
      obs: { state: 'OK', sampled_us: T },
      proc_state: 'LIVE',
      run_id: '7:3',
      feed_addr: '127.0.0.1:9100',
      feed_instance: 'qpd-1',
      sources: [{ source_id: 'tickflow_cn', role: 'SIGNAL', status: 'OK', lag_ms: '5', last_recv_us: T }],
    },
  },
  operations: { items: [] },
};

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
const ok = (body: unknown, over: Parameters<typeof inspectEnvelope>[1] = {}) => () => json(inspectEnvelope(body, over));
const fail = (code: string, status = 503) => () => json({ origin: 'web', forwarded: false, code }, status);
type Reply = (signal?: AbortSignal | null) => Response | Promise<Response>;

/** Routes inspection GETs by URL prefix; each route answers its replies in turn (the last repeats). */
function stubFetch(routes: Record<string, Reply[]>) {
  const urls: string[] = [];
  const used = new Map<string, number>();
  const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = String(input);
    urls.push(url);
    if (url === '/api/data/inspect/summary') return json(summaryEnvelope());
    const prefix = Object.keys(routes)
      .filter((p) => url.startsWith(p))
      .sort((a, b) => b.length - a.length)[0];
    if (prefix === undefined) return json({ origin: 'web', code: 'E_NOT_FOUND' }, 404);
    const n = used.get(prefix) ?? 0;
    used.set(prefix, n + 1);
    const list = routes[prefix] as Reply[];
    return (list[Math.min(n, list.length - 1)] as Reply)(init?.signal);
  });
  return { urls, spy };
}

function SourceRoute() {
  const { sid = '' } = useParams();
  return <DataSourcePage sourceId={sid} />;
}

function LocationProbe() {
  const loc = useLocation();
  return <output data-testid="location">{loc.search}</output>;
}

async function renderAt(path: string, routes: Record<string, Reply[]>) {
  const stub = stubFetch(routes);
  const fx = fixtureEngine(VIEWS);
  render(
    <RealtimeProvider engine={fx.engine}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/modules/data/sources/:sid" element={<SourceRoute />} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
  act(() => fx.hello());
  return stub;
}

const stateOf = (testId: string) => screen.getByTestId(testId).getAttribute('data-state');
const untilState = (testId: string, state: string) => waitFor(() => expect(stateOf(testId)).toBe(state));
const location = () => new URLSearchParams(screen.getByTestId('location').textContent ?? '');
const SERIES = '/api/data/inspect/series?tier=HISTORY';
const BLOCKS = '/api/data/inspect/blocks?';
const ROWS = '/api/data/inspect/rows?';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('history cache tab', () => {
  const PAGE1 = seriesPage(
    'HISTORY',
    [
      historyRow('600519.SH', { adjust_mode: 'FRONT_RATIO', anchor_day: '20261218', guard: 'PROVISIONAL' }),
      historyRow('600000.SH', { cached_days: '0', evicted_days: '4', rows: '0', lru_rank: null }),
    ],
    { next_cursor: 'tickflow_cn|600519.SH|5m|NONE', total_matched: '9007199254740993' },
  );

  it('lists series with digest-only rows and guard state, and pages by cursor', async () => {
    const { urls } = await renderAt('/modules/data/sources/tickflow_cn?tab=history', {
      [SERIES]: [ok(PAGE1), ok(seriesPage('HISTORY', [historyRow('601318.SH')]), { rolls: '2' })],
    });
    await untilState('history-series', 'ready');
    const list = screen.getByTestId('history-series');
    expect(list.textContent).toContain('共 9,007,199,254,740,993 条匹配');
    expect(list.textContent).toContain('部分（已截断）：仅显示本页');
    const evicted = within(list).getByText('600000.SH').closest('tr') as HTMLElement;
    expect(evicted.textContent).toContain('—（仅剩摘要）');
    const front = within(list).getByText('600519.SH').closest('tr') as HTMLElement;
    expect(front.textContent).toContain('PROVISIONAL');
    expect(front.textContent).toContain('20261218');

    fireEvent.click(screen.getByTestId('history-series-next'));
    await waitFor(() => expect(within(screen.getByTestId('history-series')).getByText('601318.SH')).toBeTruthy());
    expect(urls.at(-1)).toBe(`${SERIES}&source_id=tickflow_cn&after=tickflow_cn%7C600519.SH%7C5m%7CNONE&limit=100`);
    // The day rolled between the two pages: flagged, never silently mixed.
    expect(screen.getByTestId('history-series').textContent).toContain('翻页期间 qp-data 已换日');
  });

  it('applies filters only when valid and only on 查询', async () => {
    const { urls } = await renderAt('/modules/data/sources/tickflow_cn?tab=history', { [SERIES]: [ok(seriesPage('HISTORY', []))] });
    await untilState('history-series', 'empty');
    expect(screen.getByTestId('history-series').textContent).toContain('没有匹配的历史缓存序列');
    const form = screen.getByTestId('history-filter');
    fireEvent.change(within(form).getByLabelText('标的匹配'), { target: { value: 'exact' } });
    fireEvent.change(within(form).getByLabelText('标的'), { target: { value: '600519' } });
    fireEvent.submit(form);
    expect(within(form).getByRole('alert').textContent).toContain('精确标的须为');
    const before = urls.length;
    fireEvent.change(within(form).getByLabelText('标的匹配'), { target: { value: 'prefix' } });
    fireEvent.change(within(form).getByLabelText('周期'), { target: { value: '1d' } });
    fireEvent.change(within(form).getByLabelText('复权'), { target: { value: 'FRONT_RATIO' } });
    fireEvent.submit(form);
    await waitFor(() => expect(urls.length).toBe(before + 1));
    expect(urls.at(-1)).toBe(`${SERIES}&source_id=tickflow_cn&symbol_prefix=600519&period=1d&adjust_mode=FRONT_RATIO&limit=100`);
  });

  it('opens a series: day blocks (CACHED / EVICTED, 16-hex digests) and one day of cached rows', async () => {
    const blocks = {
      items: [
        { day: '20261216', state: 'EVICTED', rows: null, gaps: null, digest_hex: 'a'.repeat(16), anchor_day: null },
        { day: '20261217', state: 'CACHED', rows: '48', gaps: '1', digest_hex: 'b'.repeat(16), anchor_day: null },
      ],
      next_cursor: null,
    };
    const rows = rowsView('HISTORY', [barRow('1765950000000000', { close_e4: '9007199254740993' })], {
      start_day: '20261217',
      end_day: '20261217',
      days: [{ day: '20261217', state: 'CACHED', digest_hex: 'b'.repeat(16), anchor_day: null, rows: '1', gaps: '0' }],
    });
    const { urls } = await renderAt('/modules/data/sources/tickflow_cn?tab=history', {
      [SERIES]: [ok(seriesPage('HISTORY', [historyRow('600519.SH')]))],
      [BLOCKS]: [ok(blocks)],
      [ROWS]: [ok(rows)],
    });
    await untilState('history-series', 'ready');
    fireEvent.click(screen.getByTestId('history-open-600519.SH-5m-NONE'));
    await untilState('series-panel', 'ready');
    expect(Object.fromEntries(location())).toMatchObject({ tab: 'history', symbol: '600519.SH', period: '5m', adjust: 'NONE' });
    expect(urls.at(-1)).toBe(`${BLOCKS}source_id=tickflow_cn&symbol=600519.SH&period=5m&adjust_mode=NONE&limit=400`);
    const panel = screen.getByTestId('series-panel');
    expect((within(panel).getByText('20261216').closest('tr') as HTMLElement).textContent).toContain('EVICTED（仅摘要）');
    expect(panel.textContent).toContain('b'.repeat(16));
    expect(within(panel).queryByTestId('daily-range-form')).toBeNull(); // minute periods: one day at a time

    fireEvent.click(screen.getByTestId('block-rows-20261217'));
    await untilState('cached-rows', 'ready');
    expect(urls.at(-1)).toBe(`${ROWS}tier=HISTORY&source_id=tickflow_cn&symbol=600519.SH&period=5m&adjust_mode=NONE&start_day=20261217&end_day=20261217`);
    const rowsPanel = screen.getByTestId('cached-rows');
    expect(rowsPanel.textContent).toContain('缓存直读 · 不读穿');
    expect(within(rowsPanel).getAllByText('CACHED').length).toBeGreaterThan(0);
    expect(rowsPanel.textContent).toContain('900,719,925,474.0993');
    expect(location().get('start')).toBe('20261217');
  });

  it('deep-links a 1d range straight to its cached rows: CACHED / EVICTED / ABSENT days, rows of cached days only', async () => {
    const rows = rowsView('HISTORY', [barRow('1765900000000000')], {
      period: '1d',
      adjust_mode: 'FRONT_RATIO',
      start_day: '20251217',
      end_day: '20261217',
      days: [
        { day: '20261215', state: 'ABSENT', digest_hex: null, anchor_day: null, rows: null, gaps: null },
        { day: '20261216', state: 'EVICTED', digest_hex: 'c'.repeat(16), anchor_day: null, rows: null, gaps: null },
        { day: '20261217', state: 'CACHED', digest_hex: 'd'.repeat(16), anchor_day: '20261218', rows: '1', gaps: '0' },
      ],
      batch: { period: '1d', adjust_mode: 'FRONT_RATIO', anchor_day: '20261218' },
    });
    const { urls } = await renderAt(
      '/modules/data/sources/tickflow_cn?tab=history&symbol=600519.SH&period=1d&adjust=FRONT_RATIO&start=20251217&end=20261217',
      { [SERIES]: [ok(seriesPage('HISTORY', []))], [BLOCKS]: [ok({ items: [], next_cursor: null })], [ROWS]: [ok(rows)] },
    );
    await untilState('cached-rows', 'ready');
    expect(urls).toContain(`${ROWS}tier=HISTORY&source_id=tickflow_cn&symbol=600519.SH&period=1d&adjust_mode=FRONT_RATIO&start_day=20251217&end_day=20261217`);
    const panel = screen.getByTestId('cached-rows');
    const dayRow = (d: string) => (within(panel).getByText(d).closest('tr') as HTMLElement).textContent;
    expect(dayRow('20261215')).toContain('ABSENT');
    expect(dayRow('20261216')).toContain('EVICTED');
    expect(dayRow('20261217')).toContain('CACHED');
    expect(screen.getByTestId('cached-rows-meta').textContent).toContain('anchor_day 20261218');
    expect(screen.getByTestId('cached-rows-meta').textContent).toContain('行 1');

    // 1d ranges: up to 366 calendar days.
    const form = screen.getByTestId('daily-range-form');
    fireEvent.change(within(form).getByLabelText('起始日'), { target: { value: '2025-12-16' } });
    expect(within(form).getByRole('alert').textContent).toBe('1d 一次最多 366 个自然日');
    expect((within(form).getByRole('button') as HTMLButtonElement).disabled).toBe(true);
  });

  it('says why a read failed, retries, and keeps a refreshed list STALE when the re-read fails', async () => {
    await renderAt('/modules/data/sources/tickflow_cn?tab=history', {
      [SERIES]: [fail('E_DATA_UNAVAILABLE'), ok(seriesPage('HISTORY', [historyRow('600519.SH')])), fail('E_VIEW_PENDING')],
    });
    await untilState('history-series', 'error');
    expect(screen.getByTestId('history-series').textContent).toContain('E_DATA_UNAVAILABLE · qp-data 未运行或不可达');
    fireEvent.click(within(screen.getByTestId('history-series')).getByRole('button', { name: /重试/ }));
    await untilState('history-series', 'ready');
    fireEvent.click(within(screen.getByTestId('history-series')).getByRole('button', { name: '刷新' }));
    await untilState('history-series', 'stale');
    expect(screen.getByTestId('history-series').textContent).toContain('600519.SH');
  });

  it('shows a skeleton while the first page is in flight', async () => {
    await renderAt('/modules/data/sources/tickflow_cn?tab=history', {
      [SERIES]: [
        (signal) => new Promise<Response>((_, reject) => signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))),
      ],
    });
    expect(stateOf('history-series')).toBe('loading');
  });
});

describe('Live(D) tab', () => {
  it('is shown on the bound SIGNAL source only', async () => {
    await renderAt('/modules/data/sources/qmt_qpd?tab=live', {});
    await waitFor(() => expect(screen.getByTestId('live-gate').textContent).toContain('只在当前绑定的 SIGNAL 源页展示（当前绑定：tickflow_cn）'));
    expect(within(screen.getByTestId('live-gate')).getByRole('link').getAttribute('href')).toBe('/modules/data/sources/tickflow_cn?tab=live');
    expect(screen.queryByTestId('live-series')).toBeNull();
  });

  it('lists series and shows rows with publish_seq and per-row source, without any action', async () => {
    const live = seriesPage('LIVE', [
      {
        tier: 'LIVE', symbol: '600519.SH', period: '5m', rows: '2', gaps: '0', first_start_us: T, last_end_us: T,
        min_publish_seq: '11', max_publish_seq: '9007199254740993', incomplete: '0', source_changed: '1',
        sources: ['qmt_qpd', 'tickflow_cn'], takeover_us: null,
      },
    ]);  // prettier-ignore
    const rows = rowsView('LIVE', [barRow('1', { source: 'tickflow_cn' }), barRow('2', { source: 'qmt_qpd', source_changed: true })], {
      publish_seqs: ['11', '9007199254740993'],
    });
    const { urls } = await renderAt('/modules/data/sources/tickflow_cn?tab=live', {
      '/api/data/inspect/series?tier=LIVE': [ok(live)],
      [ROWS]: [ok(rows)],
    });
    await untilState('live-series', 'ready');
    expect(screen.getByTestId('live-series').textContent).toContain('11 – 9,007,199,254,740,993');
    fireEvent.click(screen.getByTestId('live-open-600519.SH-5m'));
    await untilState('cached-rows', 'ready');
    expect(urls.at(-1)).toBe(`${ROWS}tier=LIVE&symbol=600519.SH&period=5m`);
    const panel = screen.getByTestId('cached-rows');
    const second = within(panel).getAllByRole('row').find((r) => r.textContent?.includes('9,007,199,254,740,993')) as HTMLElement;
    expect(second.textContent).toContain('qmt_qpd');
    expect(second.textContent).toContain('换源');
    expect(document.querySelector('[data-write-gate]')).toBeNull();
  });
});

describe('staging & prefix tab', () => {
  it('lists staging blocks and day prefixes and reads their rows', async () => {
    const staging = seriesPage('STAGING', [
      { tier: 'STAGING', source_id: 'tickflow_cn', symbol: '600519.SH', period: '5m', adjust_mode: 'NONE', day: '20261217', rows: '48', gaps: '0', digest_hex: 'e'.repeat(16) },
    ]);
    const prefix = seriesPage('PREFIX', [
      { tier: 'PREFIX', source_id: 'tickflow_cn', symbol: '600000.SH', period: '1m', day: '20261218', cut_us: T, rows: '30', gaps: '0' },
    ]);
    const { urls } = await renderAt('/modules/data/sources/tickflow_cn?tab=staging', {
      '/api/data/inspect/series?tier=STAGING': [ok(staging)],
      '/api/data/inspect/series?tier=PREFIX': [ok(prefix)],
      [ROWS]: [ok(rowsView('STAGING', [barRow('1')], { start_day: '20261217', end_day: '20261217' })), ok(rowsView('PREFIX', [barRow('1')], { symbol: '600000.SH', period: '1m', cut_us: T, batch: { symbol: '600000.SH', period: '1m' } }))],
    });
    await untilState('staging-blocks', 'ready');
    await untilState('prefix-series', 'ready');
    expect(screen.getByTestId('staging-blocks').textContent).toContain('e'.repeat(16));
    fireEvent.click(screen.getByTestId('staging-open-600519.SH-5m-20261217'));
    await untilState('cached-rows', 'ready');
    expect(urls.at(-1)).toBe(`${ROWS}tier=STAGING&source_id=tickflow_cn&symbol=600519.SH&period=5m&adjust_mode=NONE&start_day=20261217&end_day=20261217`);
    fireEvent.click(screen.getByTestId('prefix-open-600000.SH-1m'));
    await waitFor(() => expect(urls.at(-1)).toBe(`${ROWS}tier=PREFIX&source_id=tickflow_cn&symbol=600000.SH&period=1m`));
    await untilState('cached-rows', 'ready');
    expect(screen.getByTestId('cached-rows-meta').textContent).toContain('前缀截止');
    expect(Object.fromEntries(location())).toMatchObject({ tab: 'staging', kind: 'PREFIX', symbol: '600000.SH', period: '1m' });
  });

  it('switching tabs drops the previous selection', async () => {
    await renderAt('/modules/data/sources/tickflow_cn?tab=staging&kind=PREFIX&symbol=600000.SH&period=1m', {
      [ROWS]: [ok(rowsView('PREFIX', [], { symbol: '600000.SH', period: '1m', cut_us: T, batch: { symbol: '600000.SH', period: '1m' } }))],
    });
    await untilState('cached-rows', 'ready');
    fireEvent.mouseDown(screen.getByTestId('source-tab-history'), { button: 0 });
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('?tab=history'));
    expect(screen.queryByTestId('cached-rows')).toBeNull();
  });
});
