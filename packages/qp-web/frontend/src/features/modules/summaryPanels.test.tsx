// Inspection-summary panels on /modules/data and the source overview: fields, the loading / unavailable / empty /
// truncated / stale states, the 10 s visible-only auto refresh, and the "Web 检视" subscriber tag.

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useParams } from 'react-router';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import { fixtureEngine, FX_NOW_US } from '@/test/fixtureEngine';

import { DataModulePage } from './DataModulePage';
import { DataSourcePage } from './DataSourcePage';
import { sourceDetail, summaryEnvelope } from './inspect.testkit';
import { SUMMARY_REFRESH_MS } from './useDataSummary';

const T = FX_NOW_US;
const obs = (state: string) => ({ state, sampled_us: T });

const VIEWS = {
  runtime_info: {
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
      obs: obs('OK'),
      proc_state: 'LIVE',
      run_id: '7:3',
      feed_addr: '127.0.0.1:9100',
      feed_instance: 'qpd-1',
      sources: [{ source_id: 'tickflow_cn', role: 'SIGNAL', status: 'OK', lag_ms: '5', last_recv_us: T }],
    },
    actors: [],
    children: [],
  },
  data_subscribers: {
    items: [
      { strategy_id: 's1', queue_depth: '0', dropped_cnt: '0', last_delivered_us: T },
      { strategy_id: 'qp-web-inspector', queue_depth: '0', dropped_cnt: '0', last_delivered_us: T },
    ],
    next_cursor: null,
  },
  strategy_sessions: { items: [] },
  operations: { items: [] },
};

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', ...headers } });
const unavailable = () => json({ origin: 'web', forwarded: false, code: 'E_DATA_UNAVAILABLE' }, 503);
const pending = () => json({ origin: 'web', forwarded: false, code: 'E_VIEW_PENDING' }, 503, { 'retry-after': '1' });

function SourceRoute() {
  const { sid = '' } = useParams();
  return <DataSourcePage sourceId={sid} />;
}

/** `replies` answer successive summary GETs (the last one repeats). */
type Reply = (signal: AbortSignal | null | undefined) => Response | Promise<Response>;

/** Never answers; rejects like fetch once aborted (unmount), so it cannot hold the tab's inspection queue. */
const hang: Reply = (signal) =>
  new Promise<Response>((_, reject) => signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))));

async function renderAt(path: string, replies: Reply[]) {
  const summaryGets: number[] = [];
  const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    if (String(input) !== '/api/data/inspect/summary') return json({ origin: 'web', code: 'E_NOT_FOUND' }, 404);
    summaryGets.push(summaryGets.length);
    const reply = replies[Math.min(summaryGets.length - 1, replies.length - 1)] as Reply;
    return reply(init?.signal);
  });
  onTestFinished(() => fetchSpy.mockRestore());
  const fx = fixtureEngine(VIEWS);
  render(
    <RealtimeProvider engine={fx.engine}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/modules/data" element={<DataModulePage />} />
          <Route path="/modules/data/sources/:sid" element={<SourceRoute />} />
        </Routes>
      </MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
  act(() => fx.hello());
  return summaryGets;
}

const stateOf = (testId: string) => screen.getByTestId(testId).getAttribute('data-state');
const untilState = (testId: string, state: string) => waitFor(() => expect(stateOf(testId)).toBe(state));
const kv = (root: HTMLElement, label: string) =>
  [...root.querySelectorAll('.qp-kv-row')].find((r) => r.querySelector('dt')?.textContent === label)?.querySelector('dd')?.textContent ?? null;

function setVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state });
}

afterEach(() => {
  vi.useRealTimers();
  setVisibility('visible');
});

describe('/modules/data summary panels', () => {
  it('show the read anchor and sequence numbers, source capabilities, cache overview and schedule', async () => {
    await renderAt('/modules/data', [() => json(summaryEnvelope())]);
    await untilState('data-clock', 'ready');
    const clock = screen.getByTestId('data-clock');
    expect(kv(clock, '读锚日 D')).toBe('20261218');
    expect(kv(clock, '换日次数')).toBe('1');
    expect(kv(clock, 'epoch_seq')).toBe('9,007,199,254,740,993'); // beyond 2^53, exact
    expect(kv(clock, 'current_seq')).toBe('9,007,199,254,741,000');
    expect(kv(clock, '允许迟到')).toBe('3 s');
    expect(kv(clock, 'T(s)')).toMatch(/^2025-12-1[78] /);
    expect(kv(clock, '维护操作')).toBe('PREFETCH VERIFY');
    expect(screen.getByTestId('data-module-page').textContent).toContain('页面可见时每 10 秒刷新');

    const caps = screen.getByTestId('data-source-caps');
    const row = (id: string) => within(caps).getByText(id).closest('tr') as HTMLElement;
    expect(row('tickflow_cn').textContent).toContain('绑定 SIGNAL');
    expect(row('tickflow_cn').textContent).toContain('外部（仅作信号）');
    expect(row('tickflow_cn').textContent).toContain('1m→5m');
    expect(row('tickflow_cn').textContent).toContain('120 / 4');
    expect(row('qmt_qpd').textContent).toContain('兜底');
    expect(row('qmt_qpd').textContent).toContain('可信');
    expect(row('qmt_qpd').textContent).toContain('是 · 盘中禁重拉');
    expect(within(caps).getByRole('link', { name: 'tickflow_cn' }).getAttribute('href')).toBe('/modules/data/sources/tickflow_cn');

    const cache = screen.getByTestId('cache-overview');
    expect(kv(cache, '行 / 上限')).toBe('123,456 / 4,000,000');
    expect(kv(cache, '序列（其中仅剩摘要）')).toBe('42 / 3');
    expect(kv(cache, '守卫 VERIFIED / PROVISIONAL')).toBe('11 / 2');
    expect(kv(cache, '转正 / 拒转')).toBe('8 / 0');
    expect(kv(cache, '上游调用')).toBe('77');
    expect(kv(cache, '每序列上限')).toBe('10,000');

    const schedule = screen.getByTestId('schedule');
    expect(kv(schedule, '盘后暂存完成日')).toBe('20261217');
    expect(kv(schedule, '盘前预热完成日')).toBe('本实例尚未执行');
    expect(kv(schedule, 'post_close_delay')).toBe('1800 s');
    expect(kv(schedule, 'pre_open_ready_hms')).toBe('09:00:00');
    expect(kv(schedule, 'front_warm_series')).toBe('12');
    for (const id of ['cache-overview', 'schedule']) expect(screen.queryByTestId(`planned-${id}`)).toBeNull();
  });

  it('stays loading until the first snapshot arrives', async () => {
    await renderAt('/modules/data', [hang]);
    for (const id of ['data-clock', 'data-source-caps', 'cache-overview', 'schedule']) expect(stateOf(id)).toBe('loading');
  });

  it('says why the summary is unavailable and retries on demand', async () => {
    const gets = await renderAt('/modules/data', [unavailable, () => json(summaryEnvelope())]);
    await untilState('cache-overview', 'error');
    expect(screen.getByTestId('cache-overview').textContent).toContain('E_DATA_UNAVAILABLE · qp-data 未运行或不可达');
    fireEvent.click(within(screen.getByTestId('cache-overview')).getByRole('button', { name: /重试/ }));
    await untilState('cache-overview', 'ready');
    expect(gets).toHaveLength(2);
  });

  it('marks an empty and a truncated source list', async () => {
    await renderAt('/modules/data', [() => json(summaryEnvelope({ sources: [] }))]);
    await untilState('data-source-caps', 'ready');
    expect(screen.getByTestId('data-source-caps').textContent).toContain('qp-data 未报告任何行情源');
  });

  it('flags a list capped at 16 sources as truncated', async () => {
    const sources = Array.from({ length: 16 }, (_, i) => sourceDetail(`src_${i}`));
    await renderAt('/modules/data', [() => json(summaryEnvelope({ sources }))]);
    await untilState('data-source-caps', 'ready');
    expect(screen.getByTestId('data-source-caps').textContent).toContain('部分（已截断）：仅前 16 个行情源');
  });

  it('keeps the last snapshot, framed STALE, when a later read fails', async () => {
    const gets = await renderAt('/modules/data', [() => json(summaryEnvelope()), unavailable]);
    await untilState('cache-overview', 'ready');
    fireEvent.click(screen.getByTestId('summary-refresh'));
    await untilState('cache-overview', 'stale');
    const cache = screen.getByTestId('cache-overview');
    expect(cache.textContent).toContain('STALE · E_DATA_UNAVAILABLE');
    expect(kv(cache, '行 / 上限')).toBe('123,456 / 4,000,000');
    expect(gets).toHaveLength(2);
  });

  it('auto-refreshes every 10 s only while visible and skips a busy inspector silently', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const gets = await renderAt('/modules/data', [() => json(summaryEnvelope()), pending, () => json(summaryEnvelope({ day_rolls: '2' }))]);
    await untilState('data-clock', 'ready');
    expect(gets).toHaveLength(1);

    act(() => vi.advanceTimersByTime(SUMMARY_REFRESH_MS));
    await waitFor(() => expect(gets).toHaveLength(2));
    // 503 E_VIEW_PENDING on an automatic read: no error, no retry, the snapshot stays.
    await untilState('data-clock', 'ready');
    expect(screen.getByTestId('data-clock').querySelector('[role="alert"]')).toBeNull();

    setVisibility('hidden');
    act(() => vi.advanceTimersByTime(3 * SUMMARY_REFRESH_MS));
    expect(gets).toHaveLength(2);

    setVisibility('visible');
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await waitFor(() => expect(gets).toHaveLength(3));
    await waitFor(() => expect(kv(screen.getByTestId('data-clock'), '换日次数')).toBe('2'));
  });

  it('tags qp-web inspector connections in the subscriber table instead of hiding them', async () => {
    await renderAt('/modules/data', [() => json(summaryEnvelope())]);
    await untilState('subscribers', 'ready');
    const subs = screen.getByTestId('subscribers');
    expect((within(subs).getByText('qp-web-inspector').closest('tr') as HTMLElement).textContent).toContain('Web 检视');
    expect((within(subs).getByText('s1').closest('tr') as HTMLElement).textContent).not.toContain('Web 检视');
  });
});

describe('source overview capabilities', () => {
  it('show what the source declares, with the heavy_gate window note', async () => {
    await renderAt('/modules/data/sources/qmt_qpd', [() => json(summaryEnvelope())]);
    await untilState('source-caps', 'ready');
    const caps = screen.getByTestId('source-caps');
    expect(kv(caps, '绑定')).toBe('兜底');
    expect(kv(caps, '外部 / 可信')).toBe('可信');
    expect(kv(caps, 'heavy_gate')).toBe('是 · 交易日 09:15–15:30 禁止离线重拉与手动维护');
    expect(kv(caps, '复权模式')).toBe('NONE');
    expect(kv(caps, '原生周期')).toBe('1m 5m');
    expect(kv(caps, '上卷对')).toBe('1m→5m');
    expect(kv(caps, '水位能力')).toBe('否');
    expect(kv(caps, '封窗 水位 / 截止')).toBe('120 / 4');
    expect(screen.queryByTestId('planned-source-caps')).toBeNull();
  });

  it('says when the summary does not carry the source', async () => {
    await renderAt('/modules/data/sources/qmt', [() => json(summaryEnvelope())]);
    await untilState('source-caps', 'ready');
    expect(screen.getByTestId('source-caps-missing').textContent).toContain('检视摘要未包含该行情源');
  });
});
