// /control write entries against a live link: the §4.6 truth table as the operator sees it (enabled entry, or a
// disabled one with its reason), and the exact envelopes the wired confirm dialogs send.

import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createHarness, makeMeta, renderLive, untilReady, type Harness } from '@/components/domain/writes.testkit';
import { resumePreviewKey } from '@/features/resume-manual';
import type { VerStr } from '@/lib/num';

import { ControlPage } from './ControlPage';

const T = '1000000000';
const MANUAL = { pause_id: 'p-m1', scope_type: 'ACCOUNT', scope_key: 'ACCOUNT:acc1', kind: 'MANUAL', pause_ver: '2', state: 'ACTIVE', reason: 'risk-check', created_us: T };
const SHUTDOWN = { pause_id: 'p-sd', scope_type: 'GLOBAL', scope_key: 'GLOBAL', kind: 'SHUTDOWN', pause_ver: '1', state: 'ACTIVE', reason: 'eod', verify_audit_id: null, created_us: T };
const EMERGENCY = { pause_id: 'p-em', scope_type: 'GLOBAL', scope_key: 'GLOBAL', kind: 'EMERGENCY', pause_ver: '4', state: 'ACTIVE', reason: 'crash', verify_audit_id: '88', created_us: T };

function views(lifecycle: 'RUNNING' | 'DRAINING'): Record<string, unknown> {
  return {
    runtime_info: {
      lifecycle: { state: lifecycle, shutdown_attempt: lifecycle === 'DRAINING' ? '2' : null, phase: null, open_orders_left: '0' },
      data: { run_id: '7:3' },
    },
    risk_and_queues: { pauses: [MANUAL, SHUTDOWN, EMERGENCY] },
    operations: { items: [] },
    account_gates: {
      items: [{ account_id: 'acc1', account_type: 'STOCK', gate_open: true, readiness: 'READY', open_barriers: '0', unknown_cnt: '0', reasons: [] }],
    },
    barriers: { barriers: [], watermarks: [], replay_marks: [] },
    audit_tail: { items: [], next_before: null },
    env_refs: { catalog_ver: '1', items: [] },
  };
}

const DRAINING_ONLY = '平台停机排空（DRAINING）中，仅允许 freeze 与中止停机';
const NO_PAUSE_WHILE_DRAINING = '平台停机排空（DRAINING）中，禁止新建暂停（允许 freeze 或中止停机）';

function entry(testId: string): { enabled: boolean; why: string | null } {
  const btn = screen.getByTestId(testId).querySelector('button') as HTMLButtonElement;
  return {
    enabled: !btn.disabled,
    why: document.getElementById(btn.getAttribute('aria-describedby') ?? '')?.textContent ?? null,
  };
}

const click = (testId: string) => fireEvent.click(screen.getByTestId(testId).querySelector('button') as HTMLButtonElement);

async function renderControl(h: Harness, live = true) {
  await renderLive(
    h,
    <MemoryRouter>
      <ControlPage />
    </MemoryRouter>,
  );
  if (live) for (const key of ['runtime_info', 'risk_and_queues', 'operations']) await untilReady(h, key);
  // Offline: views degrade to STALE but keep their last rows.
  else await screen.findByTestId('resume-p-m1');
}

function selectTarget(value: string) {
  fireEvent.change(screen.getByLabelText('暂停/冻结对象'), { target: { value } });
}

async function confirmWith(dialogId: string, reason: string | null) {
  const dlg = await screen.findByTestId(dialogId);
  if (reason !== null) fireEvent.change(within(dlg).getByLabelText(/原因/), { target: { value: reason } });
  const submit = within(dlg).getByTestId('confirm-submit') as HTMLButtonElement;
  await waitFor(() => expect(submit.disabled).toBe(false));
  fireEvent.click(submit);
  await waitFor(() => expect(within(dlg).getByTestId('confirm-result').getAttribute('data-outcome')).toBe('EXECUTED'));
  return dlg;
}

const writesTo = (h: Harness, route: string) => h.posts.filter((p) => p.url === `/api/actions/${route}`);

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('/control writes · RUNNING', () => {
  it('opens GLOBAL pause, shutdown and data-restart; refuses shutdown-abort and a GLOBAL freeze with reasons', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await renderControl(h);
    await waitFor(() => expect(entry('write-pause').enabled).toBe(true));
    expect(entry('write-shutdown').enabled).toBe(true);
    expect(entry('write-data-restart').enabled).toBe(true);
    expect(entry('write-shutdown-abort').why).toBe('仅平台处于停机排空（DRAINING）阶段时才可中止停机');
    expect(entry('write-freeze').why).toBe('冻结须先选择具体账户（不支持全局冻结）');
    expect(entry('resume-p-m1').enabled).toBe(true);
  });

  it('GLOBAL pause is a Tier B confirm that sends {cancel_open, reason} on scope GLOBAL exactly once', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await renderControl(h);
    await waitFor(() => expect(entry('write-pause').enabled).toBe(true));
    click('write-pause');
    const dlg = await screen.findByTestId('confirm-pause');
    expect(dlg.getAttribute('data-tier')).toBe('B');
    expect(document.activeElement).toBe(within(dlg).getByTestId('confirm-cancel'));
    await confirmWith('confirm-pause', 'risk-check');
    const sent = writesTo(h, 'pause');
    expect(sent).toHaveLength(1);
    expect(sent[0]?.body['scope_key']).toBe('GLOBAL');
    expect(sent[0]?.body['params']).toEqual({ cancel_open: false, reason: 'risk-check' });
  });

  it('an account pause is Tier C on ACCOUNT:<id>', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await renderControl(h);
    selectTarget('acc1');
    await waitFor(() => expect(entry('write-pause').enabled).toBe(true));
    click('write-pause');
    expect((await screen.findByTestId('confirm-pause')).getAttribute('data-tier')).toBe('C');
    await confirmWith('confirm-pause', 'investigate');
    expect(writesTo(h, 'pause')[0]?.body['scope_key']).toBe('ACCOUNT:acc1');
  });

  it('data-restart pins the visible run_id against the real route', async () => {
    const h = createHarness({ views: views('RUNNING') });
    await renderControl(h);
    await waitFor(() => expect(entry('write-data-restart').enabled).toBe(true));
    click('write-data-restart');
    const dlg = await screen.findByTestId('confirm-data-restart');
    expect(within(dlg).getByTestId('confirm-pins').textContent).toContain('7:3');
    await confirmWith('confirm-data-restart', 'data-stall');
    const sent = writesTo(h, 'data-restart');
    expect(sent).toHaveLength(1);
    expect(sent[0]?.body['scope_key']).toBe('GLOBAL');
    expect(sent[0]?.body['params']).toEqual({ run_id: '7:3', reason: 'data-stall' });
  });

  it('data-restart previews the subscribers it will disconnect', async () => {
    const subscribers = {
      items: ['alpha_1', 'beta_2', 'qp-web-inspector'].map((id) => ({ strategy_id: id, queue_depth: '0', dropped_cnt: '0', last_delivered_us: '1' })),
      next_cursor: 'c2',
    };
    const h = createHarness({ views: { ...views('RUNNING'), data_subscribers: subscribers } });
    await renderControl(h);
    await waitFor(() => expect(entry('write-data-restart').enabled).toBe(true));
    click('write-data-restart');
    const dlg = await screen.findByTestId('confirm-data-restart');
    const impact = within(dlg).getByTestId('data-restart-impact');
    await waitFor(() => expect(within(impact).getByTestId('data-subscribers-count').textContent).toBe('3+'));
    expect(within(impact).getByTestId('data-subscribers-list').textContent).toBe('将断开：alpha_1、beta_2（仅首页，另有未展开的订阅者）');
    expect(impact.textContent).toContain('其中 1 个是 qp-web 的检视短连接');
    expect(impact.textContent).toContain('断开全部策略数据连接并下发 GAP');
  });

  it('MANUAL resume opens the Tier A double-lock dialog (开门, focus on 取消, risk acknowledgement)', async () => {
    const key = resumePreviewKey({ pause_id: 'p-m1', pause_ver: '2' as VerStr });
    const h = createHarness({
      views: {
        ...views('RUNNING'),
        [key]: {
          pause: { pause_id: 'p-m1', kind: 'MANUAL', scope_key: 'ACCOUNT:acc1', pause_ver: '2' },
          lifecycle_state: 'RUNNING',
          exec_state: 'LIVE',
          as_of_us: T,
          complete: true,
          incomplete_reason: null,
          last_gate: false,
          evidence_digest: 'd1'.repeat(16),
          other_pauses: [],
          paths: [],
        },
      },
    });
    await renderControl(h);
    await waitFor(() => expect(entry('resume-p-m1').enabled).toBe(true));
    click('resume-p-m1');
    const dlg = await screen.findByTestId('resume-manual');
    expect(dlg.getAttribute('data-tier')).toBe('A');
    expect(dlg.textContent).toContain('开门');
    expect(document.activeElement).toBe(within(dlg).getByTestId('confirm-cancel'));
    expect(within(dlg).getByTestId('confirm-ack')).toBeTruthy();
    await untilReady(h, key);
    expect(writesTo(h, 'resume-manual')).toHaveLength(0);
  });

  it('SHUTDOWN / EMERGENCY releases are copy-only CLI commands: no button, no route', async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const h = createHarness({ views: views('RUNNING') });
    await renderControl(h);
    const pauses = screen.getByTestId('pauses');
    await waitFor(() => expect(within(pauses).getByText('p-sd')).toBeTruthy());
    for (const id of ['p-sd', 'p-em']) {
      const row = within(pauses).getByText(id).closest('tr') as HTMLElement;
      expect(within(row).queryByRole('button')).toBeNull();
      expect(row.textContent).toContain('仅主机 CLI');
    }
    const cards = within(screen.getByTestId('pause-cli')).getAllByTestId('cli-command-card');
    const commands = cards.map((c) => c.querySelector('.qp-cli-code code')?.textContent);
    expect(commands).toEqual([
      'qp admin shutdown-verify --pause-id p-sd --pause-ver 1 --reason "<reason>"',
      'qp admin resume --pause-id p-em --pause-ver 4 --kind EMERGENCY --verify-audit-id 88 --scope GLOBAL --reason "<reason>"',
    ]);
    const first = cards[0] as HTMLElement;
    expect(first.querySelector('.qp-cli-ph')?.textContent).toBe('"<reason>"');
    fireEvent.click(within(first).getByRole('button', { name: /复制命令/ }));
    await waitFor(() => expect(within(first).getByRole('status').textContent).toContain('已复制'));
    expect(writeText).toHaveBeenCalledWith(commands[0]);
    expect(h.posts.filter((p) => p.url.startsWith('/api/actions/'))).toHaveLength(0);
  });
});

describe('/control writes · DRAINING', () => {
  it('enables freeze and shutdown-abort; refuses pause, shutdown, data-restart and MANUAL resume with visible reasons', async () => {
    const h = createHarness({ views: views('DRAINING') });
    await renderControl(h);
    await waitFor(() => expect(entry('write-shutdown-abort').enabled).toBe(true));
    expect(entry('write-pause').why).toBe(NO_PAUSE_WHILE_DRAINING);
    expect(entry('write-shutdown').why).toBe(DRAINING_ONLY);
    expect(entry('write-data-restart').why).toBe(DRAINING_ONLY);
    expect(entry('resume-p-m1').why).toBe(DRAINING_ONLY);
    selectTarget('acc1');
    await waitFor(() => expect(entry('write-freeze').enabled).toBe(true));
    // Account-scoped pause is Tier C but still refused while DRAINING.
    expect(entry('write-pause').why).toBe(NO_PAUSE_WHILE_DRAINING);
  });

  it('freeze sends {account_id, reason: OPERATOR} without evidence; shutdown-abort pins shutdown_attempt', async () => {
    const h = createHarness({ views: views('DRAINING') });
    await renderControl(h);
    selectTarget('acc1');
    await waitFor(() => expect(entry('write-freeze').enabled).toBe(true));
    click('write-freeze');
    const fz = await confirmWith('confirm-freeze', null);
    expect(fz.getAttribute('data-tier')).toBe('C');
    expect(writesTo(h, 'freeze')[0]?.body['scope_key']).toBe('ACCOUNT:acc1');
    expect(writesTo(h, 'freeze')[0]?.body['params']).toEqual({ account_id: 'acc1', reason: 'OPERATOR' });
    fireEvent.click(within(fz).getByTestId('confirm-done'));

    await waitFor(() => expect(entry('write-shutdown-abort').enabled).toBe(true));
    click('write-shutdown-abort');
    const ab = await screen.findByTestId('confirm-shutdown-abort');
    expect(ab.getAttribute('data-tier')).toBe('B');
    await confirmWith('confirm-shutdown-abort', 'abort-shutdown');
    expect(writesTo(h, 'shutdown-abort')[0]?.body['params']).toEqual({ shutdown_attempt: '2', reason: 'abort-shutdown' });
  });
});

describe('/control writes · offline', () => {
  it.each([
    ['unresponsive', makeMeta({ exec: { state: 'unresponsive' } })],
    ['lost', makeMeta({ exec: { state: 'lost', connected: null } })],
  ])('exec %s: every write (freeze included) is disabled with the L0 reason', async (_name, meta) => {
    const h = createHarness({ views: views('RUNNING'), meta });
    await renderControl(h, false);
    selectTarget('acc1');
    await waitFor(() => expect(entry('write-freeze').why).toBe('qp-exec 非实时状态，禁止写入'));
    for (const id of ['write-pause', 'write-shutdown', 'write-shutdown-abort', 'write-data-restart', 'resume-p-m1']) {
      expect(entry(id)).toEqual({ enabled: false, why: 'qp-exec 非实时状态，禁止写入' });
    }
  });
});
