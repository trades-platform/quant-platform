// /accounts and /accounts/:id write entries: account-scoped pause (Tier C), freeze, MANUAL resume (Tier A) and
// CLI-only barrier close, wired against a live link.

import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createHarness, renderLive, untilReady, type Harness } from '@/components/domain/writes.testkit';

import { AccountDetailPage } from './AccountDetailPage';
import { AccountsPage } from './AccountsPage';

const T = '1000000000';

function views(lifecycle: 'RUNNING' | 'DRAINING'): Record<string, unknown> {
  return {
    runtime_info: {
      lifecycle: { state: lifecycle, shutdown_attempt: null, phase: null, open_orders_left: '0' },
      data: { run_id: '7:3' },
      actors: [],
    },
    account_gates: {
      items: [{ account_id: 'acc1', account_type: 'STOCK', gate_open: false, readiness: 'READY', open_barriers: '1', unknown_cnt: '0', reasons: [] }],
    },
    platform_config: { accounts: [] },
    risk_and_queues: {
      pauses: [{ pause_id: 'p-m1', scope_type: 'ACCOUNT', scope_key: 'ACCOUNT:acc1', kind: 'MANUAL', pause_ver: '2', state: 'ACTIVE', reason: 'risk-check', created_us: T }],
    },
    barriers: {
      barriers: [
        { barrier_id: '42', account_id: 'acc1', scope_level: 'ACCOUNT', symbol: null, reason: 'OPERATOR', state: 'MANUAL_HOLD', state_ver: '3', created_us: T },
      ],
      watermarks: [],
      replay_marks: [],
    },
    baselines: { open_anomalies: [] },
    ledger_detail: { cash_rows: [], position_rows: [], direction_locks: [], unallocated: [] },
    'book_ledger?account_id=acc1': { account_id: 'acc1', cash_rows: [], position_rows: [] },
    'open_intents?account_id=acc1': { items: [], truncated: false, total: '0' },
    'resume_preview?pause_id=p-m1&pause_ver=2': {
      pause: { pause_id: 'p-m1', kind: 'MANUAL', scope_key: 'ACCOUNT:acc1', pause_ver: '2' },
      lifecycle_state: lifecycle,
      exec_state: 'LIVE',
      as_of_us: T,
      complete: true,
      incomplete_reason: null,
      last_gate: false,
      evidence_digest: 'd1'.repeat(16),
      other_pauses: [],
      paths: [],
    },
  };
}

function entry(testId: string): { enabled: boolean; why: string | null } {
  const btn = screen.getByTestId(testId).querySelector('button') as HTMLButtonElement;
  return {
    enabled: !btn.disabled,
    why: document.getElementById(btn.getAttribute('aria-describedby') ?? '')?.textContent ?? null,
  };
}

async function render(h: Harness, ui: ReactNode) {
  await renderLive(h, <MemoryRouter>{ui}</MemoryRouter>);
  for (const key of ['runtime_info', 'account_gates', 'risk_and_queues']) await untilReady(h, key);
}

const writesTo = (h: Harness, route: string) => h.posts.filter((p) => p.url === `/api/actions/${route}`);

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('/accounts/:id writes', () => {
  it('RUNNING: account pause is Tier C on ACCOUNT:acc1; MANUAL resume opens; barrier close is CLI only', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await render(h, <AccountDetailPage accountId="acc1" />);
    await waitFor(() => expect(entry('write-pause').enabled).toBe(true));
    expect(entry('write-freeze').enabled).toBe(true);
    expect(entry('resume-p-m1').enabled).toBe(true);

    const barriers = screen.getByTestId('account-barriers');
    await waitFor(() => expect(within(barriers).getByTestId('cli-command-card')).toBeTruthy());
    expect(barriers.querySelector('.qp-cli-code code')?.textContent).toBe(
      'qp admin barrier-close --account acc1 --barrier-id 42 --barrier-ver 3 --evidence "<evidence-file>" --reason "<reason>"',
    );
    // Copy is the only control: no close button outside the sortable table headers.
    const controls = within(barriers).getAllByRole('button').filter((b) => !b.closest('th'));
    expect(controls.map((b) => b.textContent)).toEqual(['复制命令']);

    fireEvent.click(screen.getByTestId('write-pause').querySelector('button') as HTMLButtonElement);
    const dlg = await screen.findByTestId('confirm-pause');
    expect(dlg.getAttribute('data-tier')).toBe('C');
    fireEvent.change(within(dlg).getByLabelText(/原因/), { target: { value: 'investigate' } });
    const submit = within(dlg).getByTestId('confirm-submit') as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    await waitFor(() => expect(within(dlg).getByTestId('confirm-result').getAttribute('data-outcome')).toBe('EXECUTED'));
    expect(writesTo(h, 'pause').map((p) => [p.body['scope_key'], p.body['params']])).toEqual([
      ['ACCOUNT:acc1', { cancel_open: false, reason: 'investigate' }],
    ]);

    fireEvent.click(within(dlg).getByTestId('confirm-done'));
    fireEvent.click(screen.getByTestId('resume-p-m1').querySelector('button') as HTMLButtonElement);
    expect((await screen.findByTestId('resume-manual')).getAttribute('data-tier')).toBe('A');
  });

  it('DRAINING: freeze stays open; pause and MANUAL resume are refused with the reason', async () => {
    const h = createHarness({ views: views('DRAINING') });
    await render(h, <AccountDetailPage accountId="acc1" />);
    await waitFor(() => expect(entry('write-freeze').enabled).toBe(true));
    expect(entry('write-pause').why).toBe('平台停机排空（DRAINING）中，禁止新建暂停（允许 freeze 或中止停机）');
    expect(entry('resume-p-m1').why).toBe('平台停机排空（DRAINING）中，仅允许 freeze 与中止停机');
  });
});

describe('/accounts writes', () => {
  it('each account row has a gated pause entry that opens a Tier C confirm for that account', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await render(h, <AccountsPage />);
    await waitFor(() => expect(entry('pause-acc1').enabled).toBe(true));
    fireEvent.click(screen.getByTestId('pause-acc1').querySelector('button') as HTMLButtonElement);
    const dlg = await screen.findByTestId('confirm-pause');
    expect(dlg.getAttribute('data-tier')).toBe('C');
    expect(dlg.textContent).toContain('账户 acc1');
  });
});
