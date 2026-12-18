// /settings: Tier 1 qp-web settings form (CAS save, conflict feedback, safe gateway link) and the read-only
// platform config overview (full via `qp config`, degraded when config_management = "off").

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import { fixtureEngine } from '@/test/fixtureEngine';

import { ConfigOverview, SettingsPage, WebSettingsPanel } from './SettingsPage';
import { fmtValue, formToSettings, splitSymbols, type SettingsForm } from './settingsApi';

function Engine({ children }: { children: ReactNode }) {
  const [engine] = useState(() => fixtureEngine({}).engine);
  return <RealtimeProvider engine={engine}>{children}</RealtimeProvider>;
}

const ETAG = 'e'.repeat(64);
const ETAG2 = 'f'.repeat(64);

function reply(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

function settingsDoc(etag: string, over: Record<string, unknown> = {}) {
  return {
    origin: 'web',
    etag,
    settings: {
      gateway_url: null,
      bars_default_count: null,
      bars_default_period: null,
      bars_default_adjust: null,
      explorer_symbols: [],
      ...over,
    },
    updated_us: null,
    load_error: null,
    fallback: { gateway_url: 'http://127.0.0.1:8799/' },
    limits: { gateway_url_max: '512', bars_count_max: '500', explorer_symbols_max: '50' },
  };
}

type Route = (url: string, init?: RequestInit) => Response | null;

function stubFetch(route: Route) {
  const calls: { url: string; init?: RequestInit | undefined }[] = [];
  const fn = vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    return route(url, init) ?? reply(404, { origin: 'web', code: 'E_NOT_FOUND' });
  });
  vi.stubGlobal('fetch', fn);
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const FORM: SettingsForm = {
  gateway_url: '',
  bars_default_count: '',
  bars_default_period: '',
  bars_default_adjust: '',
  explorer_symbols: '',
};

describe('settingsApi form rules', () => {
  it.each([
    ['javascript:alert(1)', 'gateway_url'],
    ['ftp://gw.example/', 'gateway_url'],
    ['http://user:pw@gw.example/', 'gateway_url'],
    ['http://gw.example/a b', 'gateway_url'],
    [`http://gw.example/${'a'.repeat(512)}`, 'gateway_url'],
  ])('refuses gateway_url %s', (url, field) => {
    const r = formToSettings({ ...FORM, gateway_url: url });
    expect('problem' in r && r.field).toBe(field);
  });

  it('validates counts and symbols and normalises the document', () => {
    for (const bad of ['0', '501', '01', '1.5']) {
      const r = formToSettings({ ...FORM, bars_default_count: bad });
      expect('problem' in r && r.field).toBe('bars_default_count');
    }
    const badSym = formToSettings({ ...FORM, explorer_symbols: '600519.SH, 12345.SZ' });
    expect('problem' in badSym && badSym.field).toBe('explorer_symbols');
    const many = Array.from({ length: 51 }, (_, i) => `${600000 + i}.SH`).join(',');
    const tooMany = formToSettings({ ...FORM, explorer_symbols: many });
    expect('problem' in tooMany && tooMany.field).toBe('explorer_symbols');
    expect(splitSymbols('600519.sh\n000001.SZ, 600519.SH')).toEqual(['600519.SH', '000001.SZ']);
    const ok = formToSettings({
      gateway_url: ' https://gw.example:8443/w ',
      bars_default_count: '200',
      bars_default_period: '15m',
      bars_default_adjust: 'FRONT_RATIO',
      explorer_symbols: '600519.SH',
    });
    expect(ok).toEqual({
      settings: {
        gateway_url: 'https://gw.example:8443/w',
        bars_default_count: '200',
        bars_default_period: '15m',
        bars_default_adjust: 'FRONT_RATIO',
        explorer_symbols: ['600519.SH'],
      },
    });
    expect(formToSettings(FORM)).toEqual({
      settings: { gateway_url: null, bars_default_count: null, bars_default_period: null, bars_default_adjust: null, explorer_symbols: [] },
    });
  });

  it('formats config values as text', () => {
    expect(fmtValue(null)).toBe('—');
    expect(fmtValue(['BUY', 'SELL'])).toBe('BUY, SELL');
    expect(fmtValue({ name: 'COMMISSION', rate_e8: '25000' })).toBe('{name=COMMISSION rate_e8=25000}');
    expect(fmtValue(false)).toBe('false');
  });
});

describe('WebSettingsPanel', () => {
  it('saves with the etag as CAS, integers as decimal strings, and renders a safe link', async () => {
    let etag = ETAG;
    let current: Record<string, unknown> = {};
    const calls = stubFetch((url, init) => {
      if (url !== '/api/web/settings') return null;
      if (init?.method === 'POST') {
        etag = ETAG2;
        current = (JSON.parse(String(init.body)) as { settings: Record<string, unknown> }).settings;
      }
      return reply(200, settingsDoc(etag, current));
    });
    render(<WebSettingsPanel />);
    const link = await screen.findByTestId('gateway-link');
    expect(link.getAttribute('href')).toBe('http://127.0.0.1:8799/');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(link.getAttribute('target')).toBe('_blank');

    fireEvent.change(screen.getByTestId('setting-gateway-url'), { target: { value: 'https://gw.example/work' } });
    fireEvent.change(screen.getByTestId('setting-bars-count'), { target: { value: '200' } });
    fireEvent.change(screen.getByTestId('setting-bars-period'), { target: { value: '15m' } });
    fireEvent.change(screen.getByTestId('setting-symbols'), { target: { value: '600519.sh, 000001.SZ' } });
    fireEvent.click(screen.getByTestId('web-settings-save'));
    await waitFor(() => expect(screen.getByTestId('gateway-link').getAttribute('href')).toBe('https://gw.example/work'));

    const post = calls.find((c) => c.init?.method === 'POST');
    expect(post).toBeDefined();
    const headers = new Headers(post?.init?.headers);
    expect(headers.get('X-QP-Web')).toBe('1');
    expect(JSON.parse(String(post?.init?.body))).toEqual({
      expected_etag: ETAG,
      settings: {
        gateway_url: 'https://gw.example/work',
        bars_default_count: '200',
        bars_default_period: '15m',
        bars_default_adjust: null,
        explorer_symbols: ['600519.SH', '000001.SZ'],
      },
    });
  });

  it('refuses an unsafe link before posting and reloads on a CAS conflict', async () => {
    let gets = 0;
    const calls = stubFetch((url, init) => {
      if (url !== '/api/web/settings') return null;
      if (init?.method === 'POST') return reply(409, { origin: 'web', code: 'E_CONFLICT', field: 'expected_etag', etag: ETAG2 });
      gets += 1;
      return reply(200, settingsDoc(gets === 1 ? ETAG : ETAG2, gets === 1 ? {} : { bars_default_count: '300' }));
    });
    render(<WebSettingsPanel />);
    await screen.findByTestId('web-settings-form');
    fireEvent.change(screen.getByTestId('setting-gateway-url'), { target: { value: 'javascript:alert(1)' } });
    fireEvent.click(screen.getByTestId('web-settings-save'));
    expect((await screen.findByTestId('web-settings-problem')).textContent).toContain('http');
    expect(calls.some((c) => c.init?.method === 'POST')).toBe(false);

    fireEvent.change(screen.getByTestId('setting-gateway-url'), { target: { value: '' } });
    fireEvent.click(screen.getByTestId('web-settings-save'));
    await screen.findByText(/已被其他页面修改/);
    await waitFor(() => expect((screen.getByTestId('setting-bars-count') as HTMLInputElement).value).toBe('300'));
  });

  it('explains a missing qp_home', async () => {
    stubFetch((url) => (url === '/api/web/settings' ? reply(501, { origin: 'web', code: 'E_SETTINGS_UNCONFIGURED' }) : null));
    render(<WebSettingsPanel />);
    expect((await screen.findByTestId('web-settings-unavailable')).textContent).toContain('--qp-home');
  });
});

const SCHEMA = {
  schema_ver: '1',
  tiers: ['1', '2-D', '2-X', '3'],
  sections: [
    {
      path: 'exec',
      header: '[exec]',
      scope: 'exec',
      array: false,
      index_key: null,
      active_when: null,
      keys: [
        {
          name: 'max_strategies',
          key: 'exec.max_strategies',
          type: 'int',
          tier: '3',
          scope: 'exec',
          web_writable: false,
          constraints: null,
          default: '16',
          secret_ref: false,
          redacted: false,
          not_enforced_by_exec: true,
          note: null,
          lock: { code: 'NOT_ENFORCED', reason: 'qp-exec does not enforce this value' },
          cli_command: '# edit <qp.toml>: [exec] max_strategies = <value>\nqp down --config <qp.toml> --wait 60',
        },
        {
          name: 'enabled_algos',
          key: 'exec.enabled_algos',
          type: 'string[]',
          tier: '2-X',
          scope: 'exec',
          web_writable: false,
          constraints: null,
          default: ['DirectLimit'],
          secret_ref: false,
          redacted: false,
          not_enforced_by_exec: false,
          note: null,
          lock: null,
          cli_command: '# edit <qp.toml>: [exec] enabled_algos = <value>',
        },
      ],
    },
    {
      path: 'exec.accounts',
      header: '[[exec.accounts]]',
      scope: 'exec',
      array: true,
      index_key: 'account_id',
      active_when: null,
      keys: [
        {
          name: 'enabled_biz',
          key: 'exec.accounts.*.enabled_biz',
          type: 'string[]',
          tier: '3',
          scope: 'exec',
          web_writable: false,
          constraints: null,
          default: null,
          secret_ref: false,
          redacted: false,
          not_enforced_by_exec: true,
          note: null,
          lock: { code: 'NOT_ENFORCED', reason: 'x' },
          cli_command: 'x',
        },
      ],
    },
    {
      path: 'data.tickflow',
      header: '[data.tickflow]',
      scope: 'data',
      array: false,
      index_key: null,
      active_when: { 'data.source': 'tickflow' },
      keys: [
        {
          name: 'token',
          key: 'data.tickflow.token',
          type: 'secret_ref',
          tier: '3',
          scope: 'data',
          web_writable: false,
          constraints: null,
          default: null,
          secret_ref: true,
          redacted: false,
          not_enforced_by_exec: false,
          note: null,
          lock: { code: 'SECRET', reason: 'x' },
          cli_command: 'qp secrets set --config <qp.toml> --section data --name <name>',
        },
      ],
    },
  ],
};

function stateKey(key: string, schemaKey: string, section: string, tier: string, value: unknown, over: Record<string, unknown> = {}) {
  return {
    key,
    schema_key: schemaKey,
    section,
    index: null,
    tier,
    scope: section.startsWith('data') ? 'data' : 'exec',
    base_value: value,
    managed_value: null,
    effective_value: value,
    running_value: null,
    explicit: true,
    redacted: false,
    inactive: false,
    inactive_reason: null,
    ...over,
  };
}

const STATE = {
  schema_ver: '1',
  config_management: 'terminal_accept',
  env: 'sim',
  execution_group: 'g1',
  data_source: 'none',
  base_sha256: 'a'.repeat(64),
  raw_sha256: 'a'.repeat(64),
  managed_sha256: '0'.repeat(64),
  exec_config_sha256: 'b'.repeat(64),
  managed_exec_sha256: '0'.repeat(64),
  data_config_sha256: 'c'.repeat(64),
  managed_file: { present: false, applied: false },
  warnings: [],
  running: { exec_state: 'live', config_sha256: 'd'.repeat(64), pending_restart: true, data_config_sha256: null, data_pending_restart: false },
  keys: [
    stateKey('exec.max_strategies', 'exec.max_strategies', 'exec', '3', '16', { running_value: '16' }),
    stateKey('exec.enabled_algos', 'exec.enabled_algos', 'exec', '2-X', ['DirectLimit']),
    stateKey('exec.accounts.a1.enabled_biz', 'exec.accounts.*.enabled_biz', 'exec.accounts', '3', ['BUY', 'SELL'], { index: 'a1', explicit: false }),
    stateKey('data.tickflow.token', 'data.tickflow.token', 'data.tickflow', '3', 'secret://data/tickflow_token', {
      inactive: true,
      inactive_reason: "data.source != 'tickflow'",
    }),
  ],
};

describe('ConfigOverview', () => {
  it('renders every key with tier, lock, not-enforced badge, managed placeholder and the CLI card', async () => {
    const calls = stubFetch((url) => {
      if (url === '/api/config/state') return reply(200, { origin: 'tool', configured: true, result: STATE });
      if (url === '/api/config/schema') return reply(200, { origin: 'tool', configured: true, schema: SCHEMA });
      return null;
    });
    render(<ConfigOverview />, { wrapper: Engine });
    await screen.findByTestId('config-overview-full');
    expect(screen.getByTestId('config-pending-restart')).toBeTruthy();

    const maxRow = document.querySelector('tr[data-key="exec.max_strategies"]') as HTMLElement;
    expect(within(maxRow).getByTestId('not-enforced').textContent).toBe('qp-exec 未强制');
    expect(within(maxRow).getByTestId('tier3-lock')).toBeTruthy();
    const cells = maxRow.querySelectorAll('td');
    expect(cells[2]?.textContent).toBe('—');
    expect(cells[3]?.textContent).toBe('16');
    expect(cells[4]?.textContent).toBe('16');

    const bizRow = document.querySelector('tr[data-key="exec.accounts.a1.enabled_biz"]') as HTMLElement;
    expect(within(bizRow).getByTestId('not-enforced')).toBeTruthy();
    expect(bizRow.textContent).toContain('a1 · enabled_biz');

    const algos = document.querySelector('tr[data-key="exec.enabled_algos"]') as HTMLElement;
    expect(within(algos).queryByTestId('tier3-lock')).toBeNull();
    expect(within(algos).queryByTestId('not-enforced')).toBeNull();

    const token = document.querySelector('tr[data-key="data.tickflow.token"]') as HTMLElement;
    expect(token.dataset['inactive']).toBe('true');
    expect(token.textContent).toContain('秘钥引用');
    expect(token.textContent).toContain('secret://data/tickflow_token');

    fireEvent.click(within(maxRow).getByRole('button', { name: /在哪里改/ }));
    const card = await screen.findByTestId('cli-command-card');
    expect(card.textContent).toContain('max_strategies = <value>');

    // A refresh with the same schema_ver reuses the cached schema.
    fireEvent.click(screen.getByTestId('config-refresh'));
    await waitFor(() => expect(calls.filter((c) => c.url === '/api/config/state')).toHaveLength(2));
    expect(calls.filter((c) => c.url === '/api/config/schema')).toHaveLength(1);
  });

  it('degrades to the live platform_config with an enable card when unconfigured', async () => {
    stubFetch((url) =>
      url === '/api/config/state'
        ? reply(200, {
            origin: 'web',
            configured: false,
            code: 'E_CONFIG_UNCONFIGURED',
            degraded: {
              env: 'sim',
              execution_group: 'g1',
              exec_state: 'live',
              gateway_url: null,
              account_onboarding: false,
              platform_config: {
                config_sha256: 'a'.repeat(64),
                accounts: [{ account_id: 'a1', account_type: 'STOCK', entity_id: 'E1', capital_cap_e4: '5000000000', enabled_biz: ['BUY'] }],
                enabled_algos: ['DirectLimit'],
                max_legs: '64',
                max_strategies: '16',
              },
              data_config_sha256: null,
            },
          })
        : null,
    );
    render(<ConfigOverview />, { wrapper: Engine });
    const box = await screen.findByTestId('config-overview-degraded');
    expect(within(box).getByTestId('cli-command-card').textContent).toContain('config_management = "terminal_accept"');
    expect(within(box).getAllByTestId('not-enforced')).toHaveLength(2);
    expect(box.textContent).toContain('5000000000');
  });

  it('mounts as the /settings page', async () => {
    stubFetch((url) => {
      if (url === '/api/web/settings') return reply(200, settingsDoc(ETAG));
      if (url === '/api/config/state') return reply(502, { origin: 'web', code: 'E_TOOL_FAILED' });
      return null;
    });
    render(
      <MemoryRouter>
        <SettingsPage />
      </MemoryRouter>,
      { wrapper: Engine },
    );
    await screen.findByTestId('web-settings-form');
    expect((await screen.findByTestId('config-overview-error')).textContent).toContain('E_TOOL_FAILED');
  });
});
