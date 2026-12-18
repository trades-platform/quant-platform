import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import type { FetchLike } from '@/lib/api';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';
import type { MetaDoc } from '@/types/wire';

import { AppShell } from './AppShell';
import { ribbonItems } from './ConnectionRibbon';
import { AppRoutes, ROUTE_TABLE } from './router';

class SilentEventSource implements EventSourceLike {
  onerror: ((evt: Event) => void) | null = null;
  addEventListener(): void {}
  close(): void {}
}

function quietEngine(): RealtimeEngine {
  const never: FetchLike = () => new Promise<Response>(() => undefined);
  return new RealtimeEngine({
    fetchImpl: never,
    eventSourceFactory: () => new SilentEventSource(),
    documentRef: null,
    scheduleRaf: null,
  });
}

function renderApp(path: string) {
  return render(
    <RealtimeProvider engine={quietEngine()}>
      <MemoryRouter initialEntries={[path]}>
        <AppShell>
          <AppRoutes />
        </AppShell>
      </MemoryRouter>
    </RealtimeProvider>,
  );
}

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])';

describe('app/AppShell', () => {
  it('SkipLink is the first focusable element and moves focus to main#content', () => {
    renderApp('/strategies');
    const first = document.querySelector<HTMLElement>(FOCUSABLE);
    expect(first?.textContent).toBe('跳到主要内容');
    expect(first?.getAttribute('href')).toBe('#content');
    const main = document.getElementById('content');
    expect(main?.tagName).toBe('MAIN');
    expect(main?.tabIndex).toBe(-1);
    fireEvent.click(first as HTMLElement);
    expect(document.activeElement).toBe(main);
  });

  it('marks the current nav section with aria-current and keeps the 4 shell landmarks', () => {
    renderApp('/strategies/@new/deploy');
    const current = document.querySelectorAll('.qp-rail [aria-current="page"]');
    expect(current).toHaveLength(1);
    expect(current[0]?.textContent).toContain('策略与代次');
    expect(screen.getByTestId('topbar')).toBeTruthy();
    expect(document.querySelector('.qp-rail')).not.toBeNull();
    expect(document.querySelector('.qp-ribbon-area')).not.toBeNull();
    expect(screen.getByRole('button', { name: '打开导航' })).toBeTruthy();
  });

  it('renders the route title as the single h1 inside the top bar and mirrors it in document.title', async () => {
    renderApp('/accounts/acc1');
    await act(async () => {});
    const h1s = document.querySelectorAll('h1');
    expect(h1s).toHaveLength(1);
    expect(h1s[0]?.textContent).toBe('账户 acc1');
    expect(h1s[0]?.closest('[data-testid="route-title"]')).not.toBeNull();
    expect(document.querySelector('main .qp-route-title, main h1')).toBeNull();
    expect(screen.getByTestId('route-title').querySelector('a[href="/accounts"]')?.textContent).toBe('账户与门控');
    expect(document.title).toBe('账户 acc1 · QP 平台控制台');
  });

  it('the freshness ticker sits in a fixed-width, right-aligned tabular slot (no per-second jitter)', () => {
    renderApp('/orders');
    const value = screen.getByTestId('freshness').querySelector('.qp-fresh-value');
    // Always AGE_SLOT_CH characters: left-padded with digit-wide figure spaces.
    expect(value?.textContent).toBe('\u2007'.repeat(6) + '—');
    const css = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8').replace(/\s+/g, ' ');
    const rule = /\.qp-fresh-value \{([^}]*)\}/.exec(css)?.[1] ?? '';
    expect(rule).toMatch(/min-width: \d+ch/);
    expect(rule).toContain('text-align: right');
    expect(rule).toContain('tabular-nums');
    expect(/\.qp-stopwatch \{([^}]*)\}/.exec(css)?.[1]).toContain('tabular-nums');
  });

  it('lets the content column fill wide screens (no 1520px centring above 1728px) and keeps narrow screens capped', () => {
    const css = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8').replace(/\s+/g, ' ');
    expect(/\.qp-main \{ max-width: 1520px; margin-inline: auto;/.test(css)).toBe(true);
    expect(css).toContain('@media (min-width: 1729px) { .qp-main { max-width: none; } }');
  });

  it('replaces the whole console with a full-screen banner on a fatal host rejection (421)', async () => {
    const reject: FetchLike = async () =>
      new Response(JSON.stringify({ origin: 'web', code: 'E_BAD_HOST' }), { status: 421 });
    const engine = new RealtimeEngine({
      fetchImpl: reject,
      eventSourceFactory: () => new SilentEventSource(),
      documentRef: null,
      scheduleRaf: null,
    });
    render(
      <RealtimeProvider engine={engine}>
        <MemoryRouter initialEntries={['/orders']}>
          <AppShell>
            <AppRoutes />
          </AppShell>
        </MemoryRouter>
      </RealtimeProvider>,
    );
    const banner = await screen.findByTestId('fatal-host');
    expect(banner.getAttribute('role')).toBe('alert');
    expect(banner.textContent).toContain('http://127.0.0.1:<port>/');
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('控制台访问地址不受信任');
    expect(screen.queryByTestId('topbar')).toBeNull();
    expect(engine.getLinkSnapshot().writesLocked).toBe(true);
  });

  it('opens the narrow-screen navigation drawer as a modal dialog and closes it on navigation', async () => {
    renderApp('/orders');
    fireEvent.click(screen.getByRole('button', { name: '打开导航' }));
    const drawer = screen.getByTestId('nav-drawer') as HTMLDialogElement;
    expect(drawer.open).toBe(true);
    expect(drawer.getAttribute('data-variant')).toBe('sheet-left');
    const link = drawer.querySelector<HTMLAnchorElement>('a[href="/modules"]');
    await act(async () => {
      fireEvent.click(link as HTMLAnchorElement);
    });
    expect(drawer.open).toBe(false);
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('内部模块');
  });
});

describe('app/router (static table)', () => {
  it('lists the 9 route groups', () => {
    const groups = new Set(ROUTE_TABLE.map((r) => r.path.split('/')[1]));
    expect([...groups].sort()).toEqual(['', 'accounts', 'control', 'modules', 'orders', 'settings', 'strategies']);
    expect(ROUTE_TABLE.map((r) => r.name)).toEqual([
      'overview',
      'strategies',
      'strategy-new',
      'strategy',
      'strategy-deploy',
      'accounts',
      'account',
      'orders',
      'modules',
      'modules-data',
      'modules-data-source',
      'control',
      'settings',
    ]);
  });

  it.each([
    ['/strategies', '策略列表'],
    ['/strategies/new', '新建策略向导'],
    ['/strategies/s1', '策略 s1'],
    ['/strategies/@new', '策略 new'],
    ['/strategies/s1/deploy', '登记新代次 · s1'],
    ['/strategies/new/deploy', '登记新代次 · new'],
    ['/accounts', '账户与交易门'],
    ['/accounts/acc1', '账户 acc1'],
    ['/orders', '订单与队列'],
    ['/modules', '内部模块'],
    ['/modules/data', 'qp-data 内部'],
    ['/modules/data/sources/tickflow', 'tickflow'],
    ['/modules/data/sources/TickFlow', '未找到页面'],
    ['/modules/data/sources/a%2Fb', '未找到页面'],
    ['/control', '运维控制'],
    ['/settings', '平台配置'],
    ['/accounts/BAD!', '未找到页面'],
    ['/strategies/9bad', '未找到页面'],
    ['/nope', '未找到页面'],
  ])('%s → %s', (path, title) => {
    render(
      <RealtimeProvider engine={quietEngine()}>
        <MemoryRouter initialEntries={[path]}>
          <AppRoutes />
        </MemoryRouter>
      </RealtimeProvider>,
    );
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(title);
  });
});

describe('app/ConnectionRibbon', () => {
  const meta = (state: string, allowed = false) =>
    ({
      web: { sse_clients_max: '4' },
      exec: { state, start: { allowed, reason: allowed ? null : 'RUNNING' } },
    }) as unknown as MetaDoc;

  it('is empty when healthy', () => {
    expect(ribbonItems({ transport: 'stream', writesLocked: false, meta: meta('live') })).toEqual([]);
  });

  it('maps every anomaly to a 32px bar; start is offered only when start.allowed', () => {
    const kinds = (l: Parameters<typeof ribbonItems>[0]) => ribbonItems(l).map((r) => `${r.kind}${r.action ? `:${r.action}` : ''}`);
    expect(kinds({ transport: 'dead', writesLocked: false, meta: null })).toEqual(['disconnected']);
    expect(kinds({ transport: 'capacity', writesLocked: false, meta: null })).toEqual(['capacity']);
    expect(kinds({ transport: 'stream', writesLocked: true, meta: meta('live') })).toEqual(['hot-upgrade:reload']);
    expect(kinds({ transport: 'stream', writesLocked: false, meta: meta('not_running', true) })).toEqual(['not_running:start']);
    expect(kinds({ transport: 'stream', writesLocked: false, meta: meta('not_running', false) })).toEqual(['not_running']);
    expect(kinds({ transport: 'stream', writesLocked: false, meta: meta('lost') })).toEqual(['lost']);
    expect(kinds({ transport: 'stream', writesLocked: false, meta: meta('stopped_clean') })).toEqual(['stopped_clean']);
    expect(ribbonItems({ transport: 'dead', writesLocked: false, meta: null })[0]?.role).toBe('alert');
  });
});
