// /accounts 「托管接入与审批」: Tier-A onboarding dialog (no dangerous defaults), ctx handling, gates and the
// restart / rollback guidance.

import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createHarness, H32, json, makeMeta, renderLive, type Harness } from '@/components/domain/writes.testkit';

import { AccountOnboarding } from './AccountOnboarding';
import { buildOnboardParams, formProblem, onboardBlockReason, rollbackTarget, type OnboardForm, type OnboardState } from './onboardApi';

const DISK = 'd'.repeat(64);
const PREV = 'c'.repeat(64);

function onboardState(over: Partial<OnboardState> = {}): OnboardState {
  return {
    disk_config_sha256: DISK,
    disk_accounts: [{ account_id: 'a1', account_type: 'STOCK', entity_id: 'E1', capital_cap_e4: '5000000000', enabled_biz: ['BUY', 'SELL'] }],
    live_config_sha256: DISK,
    live_accounts: [],
    pending_restart: false,
    exec_state: 'live',
    fee_schedule: { schedule_id: 'cn_a', components: [{ name: 'COMMISSION', side: 'BOTH', rate_e8: '25000', min_e4: '50000' }] },
    gateway_discovery: { state: 'UNOBSERVED', items: [], needs_gateway_grant: [], detail: null },
    gateway_identities: ['qpx-g', 'qpm-g', 'qpd-g'],
    accept_pending: null,
    recent_audits: [],
    ...over,
  };
}

function views(lifecycle: 'RUNNING' | 'DRAINING') {
  return { runtime_info: { lifecycle: { state: lifecycle, shutdown_attempt: '0', phase: null, open_orders_left: '0' }, actors: [] } };
}

function harness(opts: { state?: OnboardState | null; lifecycle?: 'RUNNING' | 'DRAINING'; offline?: boolean } = {}): Harness {
  const base = opts.offline
    ? makeMeta({ exec: { state: 'not_running', connected: null, start: { allowed: true, reason: null } } })
    : makeMeta();
  const meta = { ...base, web: { ...base.web, account_onboarding: opts.state !== null } };
  return createHarness({
    meta,
    views: views(opts.lifecycle ?? 'RUNNING'),
    onGet: (url) => {
      if (url !== '/api/accounts/onboard-state') return null;
      return opts.state === null
        ? json({ origin: 'web', forwarded: false, code: 'E_ACCOUNT_ONBOARD_UNCONFIGURED' }, 501)
        : json({ origin: 'tool', result: opts.state ?? onboardState() });
    },
    onPost: (_url, body) =>
      json({
        origin: 'tool',
        result: {
          ok: true,
          idempotent: false,
          audit_id: 'aud.1',
          account_id: (body['params'] as Record<string, unknown>)['account_id'],
          prev_config_sha256: DISK,
          new_config_sha256: 'e'.repeat(64),
        },
      }),
  });
}

async function render(h: Harness) {
  await renderLive(h, <MemoryRouter><AccountOnboarding /></MemoryRouter>);
  await screen.findByTestId('onboard-discovery');
}

const manual = () => screen.getByTestId('onboard-manual') as HTMLButtonElement;

async function openDialog(): Promise<HTMLElement> {
  await waitFor(() => expect(manual().disabled).toBe(false));
  fireEvent.click(manual());
  return screen.findByTestId('onboard-dialog');
}

function fill(dlg: HTMLElement, type: 'STOCK' | 'CREDIT') {
  const q = within(dlg);
  fireEvent.change(q.getByTestId('onboard-account-id'), { target: { value: 'a2' } });
  fireEvent.click(q.getByLabelText(type));
  fireEvent.change(q.getByTestId('onboard-entity-id'), { target: { value: 'E2' } });
  fireEvent.change(q.getByLabelText(/资本上限/), { target: { value: '300000' } });
  fireEvent.click(q.getByLabelText(type === 'STOCK' ? 'BUY' : 'COLLATERAL_BUY'));
  fireEvent.click(q.getByTestId('onboard-fee-ack'));
  fireEvent.click(q.getByTestId('onboard-gateway-ack'));
  fireEvent.change(q.getByTestId('onboard-typed'), { target: { value: 'a2' } });
}

const submit = (dlg: HTMLElement) => within(dlg).getByTestId('onboard-submit') as HTMLButtonElement;

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('account onboarding dialog', () => {
  it('Tier A, focus on cancel, nothing preset; a STOCK onboarding posts the live ctx and decimal strings', async () => {
    const h = harness();
    await render(h);
    expect(screen.getByTestId('onboard-discovery').textContent).toContain('UNOBSERVED（待网关 #40 发现接口接入）');
    const dlg = await openDialog();
    expect(dlg.getAttribute('data-tier')).toBe('A');
    await waitFor(() => expect(document.activeElement).toBe(within(dlg).getByTestId('onboard-cancel')));
    const radios = within(within(dlg).getByTestId('onboard-account-type')).getAllByRole('radio') as HTMLInputElement[];
    expect(radios.map((r) => r.checked)).toEqual([false, false]);
    expect((within(dlg).getByTestId('onboard-entity-id') as HTMLInputElement).value).toBe('');
    expect((within(dlg).getByLabelText(/资本上限/) as HTMLInputElement).value).toBe('');
    expect(within(dlg).queryAllByRole('checkbox').filter((c) => (c as HTMLInputElement).checked)).toEqual([]);
    expect(dlg.textContent).toContain('qpx-g');
    expect(dlg.textContent).toContain('qpd-g');
    expect(submit(dlg).disabled).toBe(true);

    fill(dlg, 'STOCK');
    await waitFor(() => expect(submit(dlg).disabled).toBe(false));
    fireEvent.click(submit(dlg));
    await waitFor(() => expect(within(dlg).getByTestId('onboard-result').getAttribute('data-outcome')).toBe('WRITTEN'));
    const posts = h.posts.filter((p) => p.url === '/api/accounts/onboard');
    expect(posts).toHaveLength(1);
    const body = posts[0]?.body ?? {};
    expect(Object.keys(body).sort()).toEqual(['ctx', 'expected_config_sha256', 'params', 'request_key']);
    expect(body['ctx']).toEqual({ env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '7' });
    expect(body['expected_config_sha256']).toBe(DISK);
    expect(String(body['request_key'])).toMatch(/^web\.[0-9a-f-]{36}$/);
    expect(body['params']).toEqual({
      account_id: 'a2',
      account_type: 'STOCK',
      entity_id: 'E2',
      capital_cap_e4: '3000000000',
      enabled_biz: ['BUY'],
      expected_fee_schedule_id: 'cn_a',
      fee_schedule_confirmed: true,
      gateway_authorized_confirmed: true,
    });
  });

  it('CREDIT shows the fixed fail-closed text, offers collateral business only and needs the acknowledgement', async () => {
    const h = harness({ offline: true });
    await render(h);
    const dlg = await openDialog();
    fill(dlg, 'CREDIT');
    const credit = within(dlg).getByTestId('onboard-credit');
    expect(credit.textContent).toContain('买入将 fail-closed（UNSUPPORTED），直到期初基线录入');
    expect(within(within(dlg).getByTestId('onboard-biz')).getAllByRole('checkbox').map((c) => c.parentElement?.textContent)).toEqual([
      'COLLATERAL_BUY',
      'COLLATERAL_SELL',
    ]);
    expect(submit(dlg).disabled).toBe(true);
    fireEvent.click(within(dlg).getByTestId('onboard-credit-ack'));
    await waitFor(() => expect(submit(dlg).disabled).toBe(false));
    fireEvent.click(submit(dlg));
    await waitFor(() => expect(h.posts.filter((p) => p.url === '/api/accounts/onboard')).toHaveLength(1));
    const body = h.posts.find((p) => p.url === '/api/accounts/onboard')?.body ?? {};
    expect(body['ctx']).toBeNull(); // qp-exec offline: no instance triple
    expect(body['params']).toMatchObject({ account_type: 'CREDIT', enabled_biz: ['COLLATERAL_BUY'], credit_failclosed_acknowledged: true });
  });

  it('refusals are shown with their code and the write stays possible after a fix', async () => {
    const h = harness();
    h.onPost = () => json({ origin: 'tool', forwarded: false, code: 'E_INVALID_PARAMS', field: 'params.entity_id' }, 400);
    await render(h);
    const dlg = await openDialog();
    fill(dlg, 'STOCK');
    await waitFor(() => expect(submit(dlg).disabled).toBe(false));
    fireEvent.click(submit(dlg));
    const err = await within(dlg).findByTestId('onboard-error');
    expect(err.textContent).toContain('E_INVALID_PARAMS · params.entity_id');
  });
});

describe('account onboarding gates and guidance', () => {
  it('DRAINING locks the entry with the reason', async () => {
    const h = harness({ lifecycle: 'DRAINING' });
    await render(h);
    await waitFor(() => expect(screen.getByTestId('account-onboarding').textContent).toContain('平台停机过程中（DRAINING），禁止变更配置'));
    expect(manual().disabled).toBe(true);
  });

  it('an unconfigured tool shows how to enable it and never calls the state route', async () => {
    const h = harness({ state: null });
    await renderLive(h, <MemoryRouter><AccountOnboarding /></MemoryRouter>);
    expect((await screen.findByTestId('onboard-unavailable')).textContent).toContain('[web].account_onboarding = true');
    expect(screen.queryByTestId('onboard-manual')).toBeNull();
    expect(h.gets).not.toContain('/api/accounts/onboard-state');
  });

  it('pending acceptance shows the restart banner with the rollback command for the recorded prev sha', async () => {
    const pending = {
      audit_id: 'aud.9',
      action: 'ONBOARD_ACCOUNT',
      account_id: 'a2',
      account_type: 'CREDIT',
      prev_config_sha256: PREV,
      new_config_sha256: DISK,
    };
    const h = harness({
      state: onboardState({ pending_restart: true, live_config_sha256: PREV, accept_pending: { sha256: DISK, audit_ids: ['aud.9'], items: [pending] } }),
    });
    await render(h);
    const banner = screen.getByTestId('onboard-restart-banner');
    expect(banner.textContent).toContain('qp.toml 已写入新账户 a2');
    expect(banner.textContent).toContain('qp down && qp up --accept-config');
    const cmds = [...banner.querySelectorAll('.qp-cli-code code')].map((c) => c.textContent);
    expect(cmds).toEqual(['qp down && qp up --accept-config', `qp account rollback --to ${PREV}`]);
    expect(banner.textContent).toContain('卖出不受此限');
    expect(banner.textContent).not.toContain('录入期初基线');
  });
});

describe('onboardApi rules', () => {
  const ok: OnboardForm = {
    account_id: 'a2',
    account_type: 'STOCK',
    entity_id: 'E2',
    capital_cap_e4: '10000',
    enabled_biz: ['SELL', 'BUY'],
    fee_confirmed: true,
    gateway_confirmed: true,
    credit_ack: false,
    typed: 'ONBOARD',
  };

  it('mirrors the CLI field rules and never fills a dangerous field', () => {
    expect(formProblem(ok)).toBeNull();
    expect(buildOnboardParams(ok, 'cn_a')?.enabled_biz).toEqual(['BUY', 'SELL']);
    for (const bad of [
      { account_id: 'A2' },
      { account_id: 'a2\n[web]' },
      { account_type: null },
      { entity_id: '' },
      { entity_id: 'E2"' },
      { entity_id: '[web] argv=' },
      { capital_cap_e4: null },
      { capital_cap_e4: '9223372036854775808' },
      { enabled_biz: [] },
      { enabled_biz: ['COLLATERAL_BUY'] },
      { fee_confirmed: false },
      { gateway_confirmed: false },
      { typed: 'a3' },
      { account_type: 'CREDIT' as const, enabled_biz: ['COLLATERAL_BUY'] },
    ]) {
      expect(formProblem({ ...ok, ...bad })).not.toBeNull();
      expect(buildOnboardParams({ ...ok, ...bad }, 'cn_a')).toBeNull();
    }
  });

  it('write gate: live RUNNING or cleanly offline only', () => {
    const live = makeMeta();
    expect(onboardBlockReason({ meta: live, lifecycle: 'RUNNING', writesLocked: false })).toBeNull();
    expect(onboardBlockReason({ meta: live, lifecycle: 'STOPPING', writesLocked: false })).toContain('STOPPING');
    expect(onboardBlockReason({ meta: live, lifecycle: 'RUNNING', writesLocked: true })).not.toBeNull();
    const lost = makeMeta({ exec: { state: 'lost', connected: null } });
    expect(onboardBlockReason({ meta: lost, lifecycle: null, writesLocked: false })).toContain('lost');
    const launching = makeMeta({ exec: { state: 'not_running', connected: null, start: { allowed: false, reason: 'LAUNCH_IN_FLIGHT' } } });
    expect(onboardBlockReason({ meta: launching, lifecycle: null, writesLocked: false })).not.toBeNull();
  });

  it('rollback target is the prev sha of the onboarding that produced the disk config', () => {
    const audit = { audit_id: 'x', action: 'ONBOARD_ACCOUNT', prev_config_sha256: PREV, new_config_sha256: DISK };
    expect(rollbackTarget(onboardState({ recent_audits: [audit] }))).toBe(PREV);
    expect(rollbackTarget(onboardState({ recent_audits: [{ ...audit, new_config_sha256: PREV }] }))).toBeNull();
  });
});
