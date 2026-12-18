// /modules/data and /modules/data/sources/:id: page skeleton over existing views; placeholders stay inert.

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useParams } from 'react-router';
import { describe, expect, it, onTestFinished, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import { fixtureEngine, FX_NOW_US } from '@/test/fixtureEngine';

import { DataModulePage } from './DataModulePage';
import { DataSourcePage } from './DataSourcePage';
import { summaryEnvelope } from './inspect.testkit';

const T = FX_NOW_US;
const obs = (state: string) => ({ state, sampled_us: T });

const SHA = 'ab'.repeat(32);

function runtime(dataObs: unknown = obs('OK')) {
  return {
    env: 'sim',
    execution_group: 'FIXTURE',
    db_id: 'd'.repeat(32),
    boot_seq: '105',
    exec_state: 'READY',
    truncated: false,
    lifecycle: { state: 'RUNNING', shutdown_attempt: '0', phase: null, open_orders_left: '0' },
    loop: { obs: obs('OK'), lag_ms: '2', lag_p99_ms: '6' },
    journal: { obs: obs('OK'), synchronous: 'FULL', wal_bytes: '1', commits_60s: '1', write_errors: '0' },
    sessions: [],
    readiness: [],
    caps: [],
    data: {
      obs: dataObs,
      proc_state: 'LIVE',
      run_id: '105:7',
      feed_addr: '127.0.0.1:9100',
      feed_instance: 'qpd-14700-0a1b2c3d',
      config_sha256: SHA,
      sources: [
        { source_id: 'tickflow_cn', role: 'SIGNAL', status: 'GAP', src_gen: '4', lag_ms: '1800', last_recv_us: T, reconnects: '3', subscribed_symbols: '12', last_error: 'E_UPSTREAM' },
        { source_id: 'qpd_ref', role: 'REFERENCE', status: 'OK', lag_ms: '5', last_recv_us: T },
        { source_id: 'Bad-ID', role: 'SIGNAL', status: 'OK', lag_ms: null, last_recv_us: null },
      ],
    },
    actors: [],
    children: [
      { kind: 'data', name: 'qp-data', pid: '14700', proc_state: 'LIVE', run_id: '105:7', started_us: T, last_exit_reason: 'CRASH' },
      { kind: 'strategy', name: 's1', pid: '14800', proc_state: 'LIVE', started_us: T },
    ],
  };
}

const VIEWS = {
  runtime_info: runtime(),
  data_subscribers: { items: [{ strategy_id: 's1', queue_depth: '0', dropped_cnt: '0', last_delivered_us: T }], next_cursor: null },
  strategy_sessions: { items: [] },
  operations: { items: [] },
};

function SourceRoute() {
  const { sid = '' } = useParams();
  return <DataSourcePage sourceId={sid} />;
}

function LocationProbe() {
  const loc = useLocation();
  return <output data-testid="location">{`${loc.pathname}${loc.search}`}</output>;
}

type Reply = () => Response;
const jsonReply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

async function renderAt(
  path: string,
  views: Record<string, unknown> = VIEWS,
  summary: Reply = () => jsonReply(summaryEnvelope()),
  settings: () => Promise<Response> = async () => jsonReply({ origin: 'web', code: 'E_NOT_FOUND' }, 404),
) {
  const other: string[] = [];
  const globalFetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = String(input);
    if (url === '/api/data/inspect/summary') return summary();
    if (url === '/api/web/settings') return settings();
    return jsonReply({ origin: 'web', code: 'E_NOT_FOUND' }, 404);
  });
  onTestFinished(() => globalFetch.mockRestore());
  const fx = fixtureEngine(views, {
    other: (url) => {
      other.push(url);
      return null;
    },
  });
  render(
    <RealtimeProvider engine={fx.engine}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/modules/data" element={<DataModulePage />} />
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
  return { fx, other, globalFetch };
}

const waitReady = (testId: string) => waitFor(() => expect(screen.getByTestId(testId).getAttribute('data-state')).toBe('ready'));
const h1 = () => screen.getByRole('heading', { level: 1 });

describe('/modules/data', () => {
  it('shows instance, child process, sources, subscribers, explorer, restart, the summary panels and the maintenance log', async () => {
    const { other, globalFetch } = await renderAt('/modules/data');
    await waitReady('data-instance');
    expect(h1().textContent).toBe('qp-data 内部');
    expect(document.querySelector('.qp-route-crumbs a[href="/modules"]')?.textContent).toBe('内部模块');

    const card = screen.getByTestId('module-qp-data');
    expect(card.textContent).toContain('105:7');
    expect(card.textContent).toContain('127.0.0.1:9100');
    const instance = screen.getByTestId('data-instance');
    expect(instance.textContent).toContain('14,700');
    expect(instance.textContent).toContain('CRASH');
    expect(within(instance).queryByText('s1')).toBeNull();
    expect(card.textContent).toContain('qpd-14700-0a1b2c3d');
    const sha = within(card).getByTitle(SHA);
    expect(sha.tagName).toBe('CODE');
    expect(sha.textContent).toBe(`${SHA.slice(0, 12)}…`);

    const sources = screen.getByTestId('data-sources');
    expect(within(sources).getByRole('link', { name: 'tickflow_cn' }).getAttribute('href')).toBe('/modules/data/sources/tickflow_cn');
    expect(within(sources).getByText('Bad-ID').tagName).toBe('CODE');
    expect(within(sources).queryByRole('link', { name: 'Bad-ID' })).toBeNull();

    await waitReady('subscribers');
    await waitFor(() => expect(screen.getByTestId('data-read-through').querySelector('[data-testid="data-bar-explorer"]')).not.toBeNull());
    expect(screen.getByTestId('write-data-restart-data-page')).toBeTruthy();
    for (const id of ['cache-overview', 'schedule', 'maint-log']) expect(screen.queryByTestId(`planned-${id}`)).toBeNull();
    await waitFor(() => expect(screen.getByTestId('maint-log').getAttribute('data-state')).toBe('empty'));
    expect(screen.getByTestId('maint-log').textContent).toContain('尚无维护操作');
    expect(other).toEqual([]);
    // The explorer's defaults and the inspection summary; never a bar read-through.
    expect(new Set(globalFetch.mock.calls.map(([url]) => String(url)))).toEqual(
      new Set(['/api/web/settings', '/api/data/inspect/summary']),
    );
  });

  it('mounts the bar explorer once its defaults are known, so a late settings answer cannot reset a started query', async () => {
    let release: (r: Response) => void = () => undefined;
    await renderAt('/modules/data', VIEWS, undefined, () => new Promise<Response>((r) => (release = r)));
    await waitReady('data-instance');
    const section = screen.getByTestId('data-read-through');
    expect(section.querySelector('[data-testid="data-bar-explorer"]')).toBeNull();
    release(jsonReply({ origin: 'web', code: 'E_NOT_FOUND' }, 404));
    await waitFor(() => expect(section.querySelector('[data-testid="data-bar-explorer"]')).not.toBeNull());
  });

  it('keeps the quiet module state and the restart action when qp-data is DISABLED', async () => {
    await renderAt('/modules/data', { ...VIEWS, runtime_info: runtime(obs('DISABLED')) });
    await waitReady('data-instance');
    expect(screen.getByTestId('module-qp-data').textContent).toContain('该模块在当前配置下未启用');
    expect(screen.getByTestId('write-data-restart-data-page')).toBeTruthy();
  });
});

describe('/modules/data/sources/:sourceId', () => {
  it('shows the source health, breadcrumbs and a link to the explorer instead of the explorer itself', async () => {
    await renderAt('/modules/data/sources/tickflow_cn');
    await waitReady('source-overview');
    expect(h1().textContent).toBe('tickflow_cn');
    const crumbs = document.querySelector('.qp-route-crumbs') as HTMLElement;
    expect([...crumbs.querySelectorAll('a')].map((a) => a.getAttribute('href'))).toEqual(['/modules', '/modules/data']);
    expect([...crumbs.querySelectorAll('.qp-route-sep')].map((s) => s.textContent)).toEqual(['/', '/']);

    const health = screen.getByTestId('source-health');
    expect(health.textContent).toContain('GAP');
    expect(health.textContent).toContain('仅影响信号，不冻账户');
    expect(health.textContent).toContain('E_UPSTREAM');
    expect(within(health).getByText('12')).toBeTruthy();
    expect(screen.getByTestId('link-read-through').getAttribute('href')).toBe('/modules/data');
    expect(screen.queryByTestId('data-bar-explorer')).toBeNull();
    expect(screen.queryByTestId('planned-source-caps')).toBeNull();
    expect(screen.getByTestId('data-source-page').textContent).not.toContain('config_sha256');
  });

  it('says a valid but unreported source is not reported (not a 404)', async () => {
    await renderAt('/modules/data/sources/qmt');
    await waitReady('source-overview');
    expect(h1().textContent).toBe('qmt');
    expect(screen.getByTestId('source-unreported').textContent).toContain('qp-data 未报告该行情源');
  });

  it.each([
    ['?tab=history', 'history-series'],
    ['?tab=live', 'live-series'],
    ['?tab=staging', 'staging-blocks'],
  ])('%s opens %s instead of a placeholder', async (search, testId) => {
    await renderAt(`/modules/data/sources/tickflow_cn${search}`);
    await waitFor(() => expect(screen.getByTestId(testId)).toBeTruthy());
    expect(document.querySelector('[data-testid^="planned-"]')).toBeNull();
  });

  it.each(['?tab=bogus', ''])('%s falls back to the overview', async (search) => {
    await renderAt(`/modules/data/sources/tickflow_cn${search}`);
    expect(screen.getByTestId('source-overview')).toBeTruthy();
    expect(screen.getByTestId('source-caps')).toBeTruthy();
  });

  it('?tab=ops opens the maintenance panel and log instead of a placeholder', async () => {
    await renderAt('/modules/data/sources/tickflow_cn?tab=ops');
    expect(screen.getByTestId('data-maint-panel')).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId('source-maint').getAttribute('data-state')).toBe('empty'));
    expect(screen.queryByTestId('planned-source-maint')).toBeNull();
  });

  it('switches tabs through ?tab=; each cache tab reads its own cache tier, never a read-through', async () => {
    const { fx, other, globalFetch } = await renderAt('/modules/data/sources/tickflow_cn');
    await waitReady('source-overview');
    const urls = () => globalFetch.mock.calls.map(([url]) => String(url));
    expect(urls()).toEqual(['/api/data/inspect/summary']);
    for (const [tab, testId] of [
      ['history', 'history-series'],
      ['live', 'live-series'],
      ['staging', 'staging-blocks'],
    ] as const) {
      fireEvent.mouseDown(screen.getByTestId(`source-tab-${tab}`), { button: 0 });
      await waitFor(() => expect(screen.getByTestId('location').textContent).toBe(`/modules/data/sources/tickflow_cn?tab=${tab}`));
      await waitFor(() => expect(screen.getByTestId(testId)).toBeTruthy());
    }
    await waitFor(() => expect(urls()).toHaveLength(5));
    expect(urls()).toEqual([
      '/api/data/inspect/summary',
      '/api/data/inspect/series?tier=HISTORY&source_id=tickflow_cn&limit=100',
      '/api/data/inspect/series?tier=LIVE&limit=100',
      '/api/data/inspect/series?tier=STAGING&source_id=tickflow_cn&limit=100',
      '/api/data/inspect/series?tier=PREFIX&source_id=tickflow_cn&limit=100',
    ]);
    fireEvent.mouseDown(screen.getByTestId('source-tab-overview'), { button: 0 });
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/modules/data/sources/tickflow_cn'));
    await waitReady('source-overview');
    expect(new Set(fx.fetched)).toEqual(new Set(['runtime_info', 'operations']));
    expect(other).toEqual([]);
    fireEvent.mouseDown(screen.getByTestId('source-tab-ops'), { button: 0 });
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/modules/data/sources/tickflow_cn?tab=ops'));
    expect(screen.getByTestId('data-maint-panel')).toBeTruthy();
    expect(urls()).toHaveLength(5); // the page summary is not re-read per tab
  });
});
