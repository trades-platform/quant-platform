// /modules cached-bar view: manual query only, X-QP-Web header, decimal strings end to end, every result state.

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { dataBarsPath, type FetchLike } from '@/lib/api';
import { marketLocalToUs } from '@/lib/time';

import { DataBarExplorer, EMPTY_TEXT } from './DataBarExplorer';

const BIG = '4611686018427400000'; // > 2^53: must survive untouched

function row(start: string, over: Record<string, unknown> = {}) {
  return {
    bar_start_us: start,
    bar_end_us: '1781573400000000',
    open_e4: '100000',
    high_e4: '101000',
    low_e4: '99000',
    close_e4: '100500',
    volume: '200',
    amount_e4: '20000000',
    final: true,
    complete: true,
    source_changed: false,
    source: 'tickflow',
    derivation: 'NATIVE',
    ...over,
  };
}

function okBody(rows: unknown[], over: Record<string, unknown> = {}) {
  return {
    origin: 'data',
    feed_instance: 'qpd-1-ab',
    run_id: '7:3',
    request: {},
    batch: {
      symbol: '600519.SH',
      period: '5m',
      adjust_mode: 'FRONT_RATIO',
      anchor_day: '20261216',
      rows,
      segments: [{ start_idx: '0', end_idx: String(rows.length), source: 'tickflow', derivation: 'NATIVE' }],
      gaps: [['1', '2']],
      ...over,
    },
  };
}

function reply(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', ...headers } });
}

function setup(respond: () => Promise<Response>) {
  const fetchImpl = vi.fn<FetchLike>(() => respond());
  render(<DataBarExplorer fetchImpl={fetchImpl} />);
  return fetchImpl;
}

function query(symbol = '600519.SH') {
  fireEvent.change(screen.getByLabelText('标的'), { target: { value: symbol } });
  fireEvent.click(screen.getByTestId('data-bars-submit'));
}

const result = () => screen.getByTestId('data-bars-result');

beforeEach(() => {
  sessionStorage.clear();
});

describe('DataBarExplorer', () => {
  it('stays idle until the operator clicks 查询 and validates locally first', () => {
    const fetchImpl = setup(() => Promise.resolve(reply(200, okBody([]))));
    expect(result().dataset['phase']).toBe('idle');
    expect(fetchImpl).not.toHaveBeenCalled();
    query('600519');
    expect(screen.getByTestId('data-bars-problem').textContent).toContain('6 位代码');
    fireEvent.change(screen.getByLabelText('条数（1–500）'), { target: { value: '501' } });
    query('600519.SH');
    expect(screen.getByTestId('data-bars-problem').textContent).toContain('1–500');
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it('loads, then shows meta, exact big integers and final/complete pills', async () => {
    let release: (r: Response) => void = () => undefined;
    const fetchImpl = setup(() => new Promise<Response>((r) => (release = r)));
    fireEvent.change(screen.getByLabelText('复权'), { target: { value: 'FRONT_RATIO' } });
    query('600519.sh');
    expect(result().dataset['phase']).toBe('loading');
    expect((screen.getByTestId('data-bars-submit') as HTMLButtonElement).disabled).toBe(true);
    // Sent through the tab's inspector queue (one inspector request at a time), so on the next microtask.
    await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(1));
    const [url, init] = fetchImpl.mock.calls[0] ?? [];
    expect(url).toBe('/api/data/bars?mode=bars&symbol=600519.SH&period=5m&adjust_mode=FRONT_RATIO&count=100');
    expect((init?.headers as Record<string, string>)['X-QP-Web']).toBe('1');
    expect(init?.cache).toBe('no-store');

    release(reply(200, okBody([row('1781573100000000', { close_e4: BIG, volume: BIG }), row('1781573400000000', { final: false, complete: false })])));
    await waitFor(() => expect(result().dataset['phase']).toBe('ok'));
    const meta = screen.getByTestId('data-bars-meta');
    expect(within(meta).getByText('20261216')).toBeTruthy();
    expect(meta.querySelector('[data-key="行数"] code')?.textContent).toBe('2');
    expect(meta.querySelector('[data-key="缺口"] code')?.textContent).toBe('1');
    expect(meta.querySelector('[data-key="分段来源"] code')?.textContent).toBe('tickflow/NATIVE');
    expect(result().querySelector(`[data-raw="${BIG}"]`)).not.toBeNull();
    expect(within(result()).getAllByText('定稿').length).toBeGreaterThan(0);
    expect(within(result()).getByText('未定稿')).toBeTruthy();
    expect(within(result()).getByText('不完整')).toBeTruthy();
  });

  it('history mode sends market-local times as microsecond strings', async () => {
    const fetchImpl = setup(() => Promise.resolve(reply(200, okBody([], { adjust_mode: 'NONE', anchor_day: null }))));
    fireEvent.change(screen.getByLabelText('范围'), { target: { value: 'history' } });
    fireEvent.change(screen.getByLabelText('开始（UTC+8）'), { target: { value: '2026-12-16T09:30' } });
    fireEvent.change(screen.getByLabelText('结束（UTC+8）'), { target: { value: '2026-12-16T15:00' } });
    query();
    await waitFor(() => expect(result().dataset['phase']).toBe('ok'));
    expect(fetchImpl.mock.calls[0]?.[0]).toBe(
      '/api/data/bars?mode=history&symbol=600519.SH&period=5m&adjust_mode=NONE&start_us=1797384600000000&end_us=1797404400000000',
    );
    expect(within(result()).getByText(EMPTY_TEXT)).toBeTruthy();
  });

  it('a data-side 422 E_UNSUPPORTED goes through the generic error box', async () => {
    setup(() => Promise.resolve(reply(422, { origin: 'data', code: 'E_UNSUPPORTED', detail: '7m history is neither native nor a licensed rollup' })));
    query();
    const box = await screen.findByTestId('data-bars-error');
    expect(box.dataset['code']).toBe('E_UNSUPPORTED');
    expect(box.textContent).toContain('E_UNSUPPORTED');
  });

  it.each([
    [422, { origin: 'data', code: 'E_ADJUST_UNSUPPORTED', detail: '5m history as FRONT_RATIO is not served' }, '5m history as FRONT_RATIO is not served'],
    [503, { origin: 'web', code: 'E_DATA_UNAVAILABLE' }, 'qp-data 不可达'],
    [503, { origin: 'web', code: 'E_VIEW_PENDING' }, '稍后再试'],
    [502, { origin: 'web', code: 'E_DATA_PROTOCOL' }, '自检'],
  ])('error %s %j is shown with its code', async (status, body, text) => {
    setup(() => Promise.resolve(reply(status, body, { 'retry-after': '1' })));
    query();
    const box = await screen.findByTestId('data-bars-error');
    expect(box.dataset['code']).toBe(body.code);
    expect(box.textContent).toContain(text);
  });

  it('a network failure is an error state, and the form can query again', async () => {
    let fail = true;
    setup(() => (fail ? Promise.reject(new TypeError('down')) : Promise.resolve(reply(200, okBody([row('1781573100000000')])))));
    query();
    expect((await screen.findByTestId('data-bars-error')).dataset['code']).toBe('E_NETWORK');
    fail = false;
    query();
    await waitFor(() => expect(result().dataset['phase']).toBe('ok'));
  });
});

describe('cached-bar helpers', () => {
  it('converts market-local wall time and rejects impossible dates', () => {
    expect(marketLocalToUs('2026-12-16T09:30')).toBe('1797384600000000');
    expect(marketLocalToUs('2026-12-16T09:30:15')).toBe('1797384615000000');
    expect(marketLocalToUs('2026-02-30T09:30')).toBeNull();
    expect(marketLocalToUs('')).toBeNull();
  });

  it('builds the whitelisted query string', () => {
    expect(dataBarsPath({ mode: 'bars', symbol: '000001.SZ', period: '1d', adjustMode: 'NONE', count: '7' })).toBe(
      '/api/data/bars?mode=bars&symbol=000001.SZ&period=1d&adjust_mode=NONE&count=7',
    );
  });
});

describe('DataBarExplorer defaults from the qp-web settings', () => {
  it('starts from the configured period, adjust mode, count and symbol picks', () => {
    const { container } = render(
      <DataBarExplorer
        fetchImpl={vi.fn<FetchLike>()}
        defaults={{ bars_default_count: '200', bars_default_period: '15m', bars_default_adjust: 'FRONT_RATIO', explorer_symbols: ['000001.SZ'] }}
      />,
    );
    const form = screen.getByTestId('data-bars-form');
    expect((within(form).getByLabelText('周期') as HTMLSelectElement).value).toBe('15m');
    expect((within(form).getByLabelText('复权') as HTMLSelectElement).value).toBe('FRONT_RATIO');
    expect((within(form).getByLabelText(/条数/) as HTMLInputElement).value).toBe('200');
    expect([...container.querySelectorAll('datalist option')].map((o) => o.getAttribute('value'))).toContain('000001.SZ');
  });
});
