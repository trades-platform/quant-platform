// /settings Tier 2-X editor (typed wire values for keyed overrides), the accept panel (Tier A web acceptance with the
// typed `ACCEPT <sha8>`, terminal command otherwise) and the boot-refusal notice.

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { BootRefusalNotice } from '@/components/domain/BootRefusalNotice';
import { RealtimeProvider } from '@/hooks/useRealtime';
import type { BootRefusal } from '@/lib/api';
import { fixtureEngine, fixtureMeta } from '@/test/fixtureEngine';

import { AcceptPanel, ExecConfigEditor, type ExecWriter } from './ExecConfigPanel';
import { kindChange, kindText, type AcceptState, type ConfigState, type ManagedKindInfo, type StateKey } from './settingsApi';

const A = 'a'.repeat(64);
const M0 = '0'.repeat(64);
const X = '3a2c55f5'.padEnd(64, 'e');

function reply(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

function stubFetch(route: (url: string) => Response | null) {
  const calls: { url: string; body: Record<string, unknown> | null }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, body: typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : null });
      return route(url) ?? reply(404, { origin: 'web', code: 'E_NOT_FOUND' });
    }),
  );
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const kind = (k: ManagedKindInfo['kind'], over: Partial<ManagedKindInfo> = {}): ManagedKindInfo => ({
  kind: k,
  min: '0',
  max: '0',
  choices: [],
  scope: 'exec',
  ...over,
});

function row(key: string, managedKey: string, value: unknown, info: ManagedKindInfo, over: Partial<StateKey> = {}): StateKey {
  const parts = key.split('.');
  return {
    key,
    schema_key: key,
    section: parts.length > 3 ? parts.slice(0, 2).join('.') : parts.slice(0, -1).join('.'),
    index: parts.length > 3 ? (parts[2] ?? null) : null,
    tier: '2-X',
    scope: 'exec',
    base_value: value,
    managed_value: null,
    effective_value: value,
    explicit: true,
    redacted: false,
    inactive: false,
    inactive_reason: null,
    web_writable: true,
    managed_key: managedKey,
    managed_kind: info,
    ...over,
  };
}

function accept(over: Partial<AcceptState> = {}): AcceptState {
  return {
    required: true,
    code: 'E_CONFIG_UNACCEPTED',
    upto_seq: '2',
    accepted_upto_seq: '0',
    managed_edited: true,
    managed_exec_sha256: 'f'.repeat(64),
    accepted_managed_exec_sha256: M0,
    exec_config_sha256: X,
    accepted_exec_config_sha256: null,
    includes_onboarding: false,
    snapshot: null,
    pending: [
      {
        audit_id: 'cfg.2.0000abcd',
        seq: '2',
        action: 'APPLY',
        scope: 'exec',
        log: 'config_audit.jsonl',
        changes: [{ key: 'exec.account_overrides.a1.capital_cap_e4', before: '5000000000', after: '6000000000' }],
      },
    ],
    ...over,
  };
}

function state(over: Partial<ConfigState> = {}): ConfigState {
  return {
    schema_ver: '1',
    config_management: 'web_accept',
    env: 'sim',
    execution_group: 'FIXTURE',
    data_source: 'none',
    base_sha256: A,
    managed_sha256: M0,
    exec_config_sha256: X,
    managed_exec_sha256: M0,
    data_config_sha256: 'b'.repeat(64),
    managed_file: { present: false, applied: false },
    merged: true,
    pending: null,
    warnings: [],
    keys: [
      row('exec.enabled_algos', 'exec.enabled_algos', ['DirectLimit'], kind('names', { min: '1', max: '16' })),
      row('exec.accounts.a1.capital_cap_e4', 'exec.account_overrides.a1.capital_cap_e4', '5000000000', kind('int', { min: '1', max: '9223372036854775807' })),
      row('data.enabled', 'data.enabled', false, kind('bool')),
      row('sim.instruments.600519.SH.inst_class', 'sim.instrument_overrides."600519.SH".inst_class', 'MAIN', kind('enum', { choices: ['MAIN', 'STAR'] })),
    ],
    accept: accept(),
    ...over,
  };
}

async function mount(node: ReactNode, meta = fixtureMeta()) {
  const fx = fixtureEngine({}, { meta });
  render(
    <RealtimeProvider engine={fx.engine}>
      <MemoryRouter>{node}</MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
  act(() => fx.hello());
  return fx;
}

const OFFLINE = fixtureMeta({ state: 'stopped_clean', connected: null, start: { allowed: true, reason: null } });

describe('ExecConfigEditor', () => {
  it('stages keyed overrides and typed values with the overlay keys', async () => {
    const sent: Readonly<Record<string, unknown>>[] = [];
    const w: ExecWriter = {
      busy: null,
      block: null,
      run: async (_op, body) => {
        sent.push(body);
        return null;
      },
    };
    await mount(<ExecConfigEditor st={state()} w={w} />);
    fireEvent.change(screen.getByTestId('exec-input-exec.account_overrides.a1.capital_cap_e4'), { target: { value: '6000000000' } });
    fireEvent.change(screen.getByTestId('exec-input-data.enabled'), { target: { value: 'true' } });
    fireEvent.change(screen.getByTestId('exec-input-exec.enabled_algos'), { target: { value: 'DirectLimit, TWAP' } });
    fireEvent.change(screen.getByTestId('exec-input-sim.instrument_overrides."600519.SH".inst_class'), { target: { value: 'STAR' } });
    fireEvent.click(screen.getByTestId('exec-stage'));
    expect(sent).toHaveLength(1);
    expect(sent[0]?.['changes']).toEqual([
      { key: 'exec.enabled_algos', value: ['DirectLimit', 'TWAP'] },
      { key: 'exec.account_overrides.a1.capital_cap_e4', value: '6000000000' },
      { key: 'data.enabled', value: true },
      { key: 'sim.instrument_overrides."600519.SH".inst_class', value: 'STAR' },
    ]);
  });

  it('leaves untouched optional fields alone (no value is not a problem) so other keys still stage', async () => {
    const refPx = kind('int', { min: '1', max: '9223372036854775807' });
    const days = kind('days', { min: '1', max: '3660' });
    expect(kindChange('sim.instrument_overrides."600519.SH".ref_px_e4', refPx, kindText('int', null), null)).toBeNull();
    expect(kindChange('sim.calendar', days, kindText('days', []), [])).toBeNull();
    // ... but a value typed into them is still validated
    expect(kindChange('sim.calendar', days, '2026', [])).toEqual({ problem: 'sim.calendar：取值不合规 2026' });

    const sent: Readonly<Record<string, unknown>>[] = [];
    const base = state();
    const st = state({
      keys: [
        ...base.keys,
        row('sim.instruments.600519.SH.ref_px_e4', 'sim.instrument_overrides."600519.SH".ref_px_e4', null, refPx),
        row('sim.calendar', 'sim.calendar', [], days),
      ],
    });
    await mount(
      <ExecConfigEditor
        st={st}
        w={{
          busy: null,
          block: null,
          run: async (_op, body) => {
            sent.push(body);
            return null;
          },
        }}
      />,
    );
    fireEvent.change(screen.getByTestId('exec-input-exec.account_overrides.a1.capital_cap_e4'), { target: { value: '6000000000' } });
    fireEvent.click(screen.getByTestId('exec-stage'));
    expect(screen.queryByTestId('exec-config-problem')).toBeNull();
    expect(sent[0]?.['changes']).toEqual([{ key: 'exec.account_overrides.a1.capital_cap_e4', value: '6000000000' }]);
  });

  it('rejects an out-of-range capital cap before sending', async () => {
    const run = vi.fn();
    await mount(<ExecConfigEditor st={state()} w={{ busy: null, block: null, run }} />);
    fireEvent.change(screen.getByTestId('exec-input-exec.account_overrides.a1.capital_cap_e4'), { target: { value: '0' } });
    fireEvent.click(screen.getByTestId('exec-stage'));
    expect(screen.getByTestId('exec-config-problem').textContent).toContain('capital_cap_e4');
    expect(run).not.toHaveBeenCalled();
  });
});

describe('AcceptPanel', () => {
  it('web_accept: Tier A dialog needs qp-exec stopped and the exact ACCEPT <sha8> text', async () => {
    const calls = stubFetch((url) =>
      url === '/api/config/accept'
        ? reply(200, { origin: 'tool', result: { ok: true, idempotent: false, audit_id: 'cfg.3.0000abcd', kind: 'CHANGES', accepted_upto_seq: '2' } })
        : null,
    );
    const onChanged = vi.fn();
    const onboarding = {
      audit_id: 'aud.1.0000abcd',
      seq: '1',
      action: 'ONBOARD_ACCOUNT',
      log: 'onboard_audit.jsonl',
      account_id: 'a2',
      account_type: 'CREDIT',
      entity_id: 'E2',
      capital_cap_e4: '3000000000',
      enabled_biz: ['COLLATERAL_BUY', 'COLLATERAL_SELL'],
    };
    const st = state({ accept: accept({ includes_onboarding: true, pending: [onboarding, ...accept().pending] }) });
    await mount(<AcceptPanel st={st} onChanged={onChanged} />, OFFLINE);
    const panel = screen.getByTestId('accept-panel');
    expect(within(panel).getByTestId('accept-pending').textContent).toContain('6000000000');
    await waitFor(() => expect((screen.getByTestId('accept-open') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('accept-open'));
    // the Tier-A dialog itself shows what is accepted: every pending change and every onboarded account field
    const dialog = screen.getByTestId('accept-dialog');
    const changes = within(dialog).getByTestId('accept-dialog-changes').textContent ?? '';
    expect(changes).toContain('exec.account_overrides.a1.capital_cap_e4: 5000000000 → 6000000000');
    expect(changes).toContain('enabled_biz COLLATERAL_BUY, COLLATERAL_SELL');
    const acct = within(dialog).getByTestId('accept-dialog-accounts').querySelector('tr[data-account="a2"]') as HTMLElement;
    expect(Array.from(acct.querySelectorAll('td')).map((td) => td.textContent)).toEqual([
      'a2',
      'CREDIT',
      'E2',
      '3000000000',
      'COLLATERAL_BUY, COLLATERAL_SELL',
    ]);
    const confirm = screen.getByTestId('accept-confirm') as HTMLButtonElement;
    fireEvent.change(screen.getByTestId('accept-text'), { target: { value: 'ACCEPT 3a2c55f' } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(screen.getByTestId('accept-text'), { target: { value: 'ACCEPT 3a2c55f5' } });
    expect(confirm.disabled).toBe(true); // onboarding: gateway confirmation still missing
    fireEvent.click(screen.getByTestId('accept-gateway'));
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(calls.some((c) => c.url === '/api/config/accept')).toBe(true));
    const body = calls.find((c) => c.url === '/api/config/accept')?.body ?? {};
    expect(body).toMatchObject({
      ctx: null,
      manual: false,
      confirm_text: 'ACCEPT 3a2c55f5',
      gateway_authorized_confirmed: true,
      expected: { upto_seq: '2', exec_config_sha256: X, managed_exec_sha256: 'f'.repeat(64) },
    });
    expect(String(body['request_key'])).toMatch(/^web\./);
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('keeps the accept button disabled while qp-exec runs and offers only the terminal path otherwise', async () => {
    await mount(<AcceptPanel st={state()} onChanged={() => undefined} />);
    expect((screen.getByTestId('accept-open') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('cli-command-card').textContent).toContain('qp up --accept-config');
  });

  it('terminal_accept: no web acceptance', async () => {
    await mount(<AcceptPanel st={state({ config_management: 'terminal_accept' })} onChanged={() => undefined} />, OFFLINE);
    expect(screen.queryByTestId('accept-open')).toBeNull();
    expect(screen.getByTestId('cli-command-card').textContent).toContain('qp up --accept-config');
  });
});

describe('BootRefusalNotice', () => {
  it('shows the refusal code, reason and details', () => {
    const refusal: BootRefusal = {
      code: 'E_CAPITAL_CAP_BELOW_ALLOCATION',
      reason: 'account a1: activated allocations exceed capital_cap_e4',
      details: [{ account_id: 'a1', total_allocation_e4: '9000', capital_cap_e4: '5000' }],
      exec_config_sha256: X,
      launch_key: 'web.0000-launch-abcdef',
      pid: '42',
      ts_us: '1',
    };
    render(
      <MemoryRouter>
        <BootRefusalNotice refusal={refusal} />
      </MemoryRouter>,
    );
    const box = screen.getByTestId('boot-refusal');
    expect(box.dataset['code']).toBe('E_CAPITAL_CAP_BELOW_ALLOCATION');
    expect(screen.getByTestId('boot-refusal-details').textContent).toContain('capital_cap_e4=5000');
    expect(box.textContent).toContain('abcdef');
  });
});
