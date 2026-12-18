import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ReceiptFeed, receiptFeed } from '@/hooks/useReceipts';
import { blockingReceipt, useWriteGate } from '@/hooks/useWriteGate';
import type { FetchLike } from '@/lib/api';
import { parseStoredJson } from '@/lib/json';
import type { VerStr } from '@/lib/num';
import { RECEIPTS_KEY, ReceiptLedger, type ReceiptRecord, type StorageLike } from '@/lib/writes';
import type { ResumePreviewData } from '@/types/wire';

import { CliCommandCard } from './CliCommandCard';
import { ConfirmWrite } from './ConfirmWrite';
import { ReceiptDock } from './ReceiptDock';
import { ResumeManualDialog, resumePreviewKey } from './TierAResumeDialog';
import { createHarness, deferred, H32, H64, json, renderLive, untilReady, type Harness } from './writes.testkit';

const RUNTIME_INFO = { lifecycle: { state: 'RUNNING' } };

function memoryStorage(): StorageLike & { map: Map<string, string> } {
  const map = new Map<string, string>();
  return {
    map,
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => {
      map.set(k, v);
    },
    removeItem: (k) => {
      map.delete(k);
    },
  };
}

function storedReceipts(): ReceiptRecord[] {
  return (parseStoredJson(sessionStorage.getItem(RECEIPTS_KEY) ?? '[]') as ReceiptRecord[]) ?? [];
}

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// ---------------------------------------------------------------- ConfirmWrite (wired)

function PauseConfirm({ onCancel = () => undefined }: { onCancel?: () => void }) {
  return (
    <ConfirmWrite
      open
      tier="C"
      title="暂停账户 acc1"
      scopeKey="ACCOUNT:acc1"
      summary="暂停 acc1 新开仓。"
      confirmLabel="确认暂停"
      reasonRequired
      write={{
        route: 'pause',
        params: (reason) => ({ scope_type: 'ACCOUNT', target: 'acc1', reason: reason ?? '' }),
        feed: new ReceiptFeed(new ReceiptLedger(), { autoRecover: false }),
      }}
      onCancel={onCancel}
      testId="cw"
    />
  );
}

async function openPause(h: Harness, onCancel?: () => void) {
  await renderLive(h, <PauseConfirm {...(onCancel ? { onCancel } : {})} />);
  await untilReady(h, 'runtime_info');
  fireEvent.change(screen.getByLabelText(/原因/), { target: { value: 'risk-check' } });
  const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
  await waitFor(() => expect(submit.disabled).toBe(false));
  return submit;
}

describe('domain/ConfirmWrite write pipeline', () => {
  it('freezes request_key at review, re-mints it when params change, aborts view GETs, persists PENDING with sha256 and EXECUTES once', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO } });
    const abort = vi.spyOn(h.engine, 'abortInFlightViews');
    let pendingAtPost: ReceiptRecord | undefined;
    h.onPost = (url, body) => {
      if (url === '/api/actions/pause') {
        expect(abort).toHaveBeenCalledTimes(1);
        pendingAtPost = storedReceipts().find((r) => r.request_key === body['request_key']);
      }
      return json({ origin: 'exec', status: 'OK', result: null });
    };
    await renderLive(h, <PauseConfirm />);
    await untilReady(h, 'runtime_info');
    const key0 = screen.getByTestId('confirm-request-key').textContent ?? '';
    expect(key0).toMatch(/^web\.[0-9a-f-]{36}$/);
    act(() => h.source().emit('ping', { web_now_us: '1000000100', exec_fresh_us: '999900000' }));
    expect(screen.getByTestId('confirm-request-key').textContent).toBe(key0);

    fireEvent.change(screen.getByLabelText(/原因/), { target: { value: 'risk-check' } });
    const key1 = screen.getByTestId('confirm-request-key').textContent ?? '';
    expect(key1).not.toBe(key0);

    fireEvent.click(screen.getByTestId('confirm-submit'));
    await screen.findByTestId('confirm-result');
    const writes = h.posts.filter((p) => p.url === '/api/actions/pause');
    expect(writes).toHaveLength(1);
    expect(Object.keys(writes[0]?.body ?? {}).sort()).toEqual(['ctx', 'params', 'request_key', 'scope_key']);
    expect(writes[0]?.body['request_key']).toBe(key1);
    expect(writes[0]?.body['ctx']).toEqual({ env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '7' });
    expect(pendingAtPost?.state).toBe('PENDING');
    expect(pendingAtPost?.body_sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(screen.getByTestId('confirm-result').getAttribute('data-outcome')).toBe('EXECUTED');
    expect(storedReceipts().find((r) => r.request_key === key1)?.state).toBe('EXECUTED');
    expect(screen.queryByTestId('confirm-submit')).toBeNull();
  });

  it('typed rejection → REJECTED with the error text', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO } });
    h.onPost = () => json({ origin: 'exec', status: 'ERR', code: 'E_CONFLICT', field: null, detail: null }, 409);
    const submit = await openPause(h);
    fireEvent.click(submit);
    const res = await screen.findByTestId('confirm-result');
    expect(res.getAttribute('data-outcome')).toBe('REJECTED');
    expect(res.textContent).toContain('对象已被修改');
  });

  it.each([
    ['502 E_DELIVERY_UNKNOWN', () => json({ origin: 'web', forwarded: true, code: 'E_DELIVERY_UNKNOWN' }, 502)],
    ['unparseable 5xx', () => new Response('<html>bad gateway</html>', { status: 503 })],
    [
      'network error',
      () => {
        throw new TypeError('network');
      },
    ],
  ])('%s → UNKNOWN "可能已送达/可能已生效", receipt kept UNKNOWN, never retried', async (_name, reply) => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO } });
    h.onPost = reply;
    const submit = await openPause(h);
    fireEvent.click(submit);
    const res = await screen.findByTestId('confirm-result');
    expect(res.getAttribute('data-outcome')).toBe('UNKNOWN');
    expect(res.getAttribute('role')).toBe('alert');
    expect(res.textContent).toContain('可能已送达/可能已生效');
    await new Promise((r) => setTimeout(r, 50));
    expect(h.posts.filter((p) => p.url === '/api/actions/pause')).toHaveLength(1);
    expect(storedReceipts().at(-1)?.state).toBe('UNKNOWN');
  });

  it('IN_FLIGHT: Esc does not close, 取消 is disabled, progress is shown and a forced close is re-shown', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO } });
    const gate = deferred<Response>();
    h.onPost = () => gate.promise;
    const onCancel = vi.fn();
    const submit = await openPause(h, onCancel);
    fireEvent.click(submit);
    const progress = await screen.findByTestId('confirm-progress');
    expect(progress.textContent).toContain('不会自动重试');
    const dialog = screen.getByTestId('cw') as HTMLDialogElement;
    expect(dialog.getAttribute('data-in-flight')).toBe('true');
    expect((screen.getByTestId('confirm-cancel') as HTMLButtonElement).disabled).toBe(true);

    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(dialog.open).toBe(true);
    expect(onCancel).not.toHaveBeenCalled();

    dialog.close();
    await waitFor(() => expect(dialog.open).toBe(true));
    expect(onCancel).not.toHaveBeenCalled();

    await act(async () => {
      gate.resolve(json({ origin: 'exec', status: 'OK', result: null }));
    });
    expect((await screen.findByTestId('confirm-result')).getAttribute('data-outcome')).toBe('EXECUTED');
    fireEvent.click(screen.getByTestId('confirm-done'));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('an unresolved UNKNOWN for the same (action, scope) blocks a non-C write', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, operations: {}, risk_and_queues: {} } });
    const storage = memoryStorage();
    const ledger = new ReceiptLedger(storage);
    ledger.add({
      request_key: 'web.prev',
      action: 'withdraw',
      scope_key: 'ACCOUNT:acc1',
      state: 'UNKNOWN',
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
    });
    await renderLive(
      h,
      <ConfirmWrite
        open
        tier="B"
        title="撤单"
        scopeKey="ACCOUNT:acc1"
        summary="-"
        confirmLabel="确认"
        write={{ route: 'withdraw', params: () => ({}), feed: new ReceiptFeed(ledger, { autoRecover: false }) }}
        onCancel={() => undefined}
      />,
    );
    await waitFor(() => expect(screen.getByText(/存在未决 UNKNOWN 回执（web\.prev）/)).toBeTruthy());
  });

  it('an in-flight PENDING for the same (action, scope) blocks a non-C write in ConfirmWrite', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, operations: {}, risk_and_queues: {} } });
    const ledger = new ReceiptLedger(memoryStorage());
    ledger.add({
      request_key: 'web.inflight',
      action: 'withdraw',
      scope_key: 'ACCOUNT:acc1',
      state: 'PENDING',
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
    });
    await renderLive(
      h,
      <ConfirmWrite
        open
        tier="B"
        title="撤单"
        scopeKey="ACCOUNT:acc1"
        summary="-"
        confirmLabel="确认"
        write={{ route: 'withdraw', params: () => ({}), feed: new ReceiptFeed(ledger, { autoRecover: false }) }}
        onCancel={() => undefined}
      />,
    );
    await waitFor(() => expect(screen.getByText(/存在发送中的回执（web\.inflight）/)).toBeTruthy());
    expect((screen.getByRole('button', { name: '确认' }) as HTMLButtonElement).disabled).toBe(true);
    expect(h.posts.filter((p) => p.url.startsWith('/api/actions/'))).toHaveLength(0);
  });

  it('useWriteGate sees an in-flight PENDING: blocks a GLOBAL pause, never a narrow ACCOUNT pause', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, operations: {}, risk_and_queues: {} } });
    new ReceiptLedger().add({
      request_key: 'web.global-pending',
      action: 'pause',
      scope_key: 'GLOBAL',
      state: 'PENDING',
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
    });
    new ReceiptLedger().add({
      request_key: 'web.acct-pending',
      action: 'pause',
      scope_key: 'ACCOUNT:acc1',
      state: 'PENDING',
      web_instance: H32,
      build_id: H64,
      boot_seq: '7',
    });
    function GateProbe({ scopeKey }: { scopeKey: string }) {
      const gate = useWriteGate({ action: 'pause', scopeKey });
      return <span data-testid={`gate-${scopeKey}`}>{gate.reason ?? 'OPEN'}</span>;
    }
    await renderLive(
      h,
      <>
        <GateProbe scopeKey="GLOBAL" />
        <GateProbe scopeKey="ACCOUNT:acc1" />
      </>,
    );
    act(() => receiptFeed.refresh());
    try {
      await waitFor(() =>
        expect(screen.getByTestId('gate-GLOBAL').textContent).toBe(
          '存在发送中的回执（web.global-pending），禁止重复发送，请先查询回执',
        ),
      );
      expect(screen.getByTestId('gate-ACCOUNT:acc1').textContent).not.toContain('web.acct-pending');
      expect(blockingReceipt(receiptFeed.getSnapshot(), 'pause', 'GLOBAL')?.request_key).toBe('web.global-pending');
      expect(blockingReceipt(receiptFeed.getSnapshot(), 'pause', 'ACCOUNT:acc1')).toBeNull();
    } finally {
      sessionStorage.clear();
      act(() => receiptFeed.refresh());
    }
  });
});

// ---------------------------------------------------------------- ReceiptDock + audit-receipt recovery

function unknownReceipt(key = 'web.k1'): ReceiptRecord {
  return {
    request_key: key,
    route: 'freeze',
    action: 'freeze',
    scope_key: 'ACCOUNT:acc2',
    state: 'UNKNOWN',
    web_instance: H32,
    build_id: H64,
    boot_seq: '7',
    body: {
      ctx: { env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '7' as VerStr },
      request_key: key,
      scope_key: 'ACCOUNT:acc2',
      params: { reason: 'OPERATOR' },
    },
    code: 'E_DELIVERY_UNKNOWN',
  };
}

describe('domain/ReceiptDock audit-receipt recovery', () => {
  it('probes audit-receipt at 1s / 3s / 10s with the original route + body, then offers manual 查回执', async () => {
    vi.useFakeTimers();
    const calls: Record<string, unknown>[] = [];
    let outcome = 'NOT_FOUND';
    const fetchImpl = vi.fn<FetchLike>(async (input, init) => {
      expect(String(input)).toBe('/api/actions/audit-receipt');
      calls.push(parseStoredJson(String(init?.body)) as Record<string, unknown>);
      return json({ origin: 'exec', outcome });
    });
    const ledger = new ReceiptLedger(memoryStorage());
    ledger.add(unknownReceipt());
    const feed = new ReceiptFeed(ledger, { fetchImpl });
    render(<ReceiptDock feed={feed} inline />);

    const tick = async (ms: number) => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    };
    await tick(999);
    expect(calls).toHaveLength(0);
    await tick(1);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual({
      route: 'freeze',
      ctx: { env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '7' },
      request_key: 'web.k1',
      scope_key: 'ACCOUNT:acc2',
      params: { reason: 'OPERATOR' },
    });
    await tick(2999);
    expect(calls).toHaveLength(1);
    await tick(1);
    expect(calls).toHaveLength(2);
    await tick(10_000);
    expect(calls).toHaveLength(3);
    await tick(60_000);
    expect(calls).toHaveLength(3);

    const row = screen.getByTestId('receipt-row');
    expect(row.getAttribute('data-state')).toBe('UNKNOWN');
    expect(within(row).getByTestId('receipt-audit').textContent).toContain('NOT_FOUND');
    expect(row.textContent).toContain('可能已送达/可能已生效');
    // Unresolved UNKNOWN can never be dismissed or cleared.
    expect(within(row).queryByRole('button', { name: /移除回执/ })).toBeNull();
    feed.clearSettled();
    expect(screen.getByTestId('receipt-row')).toBeTruthy();

    outcome = 'COMMITTED';
    fireEvent.click(within(row).getByTestId('receipt-check'));
    await tick(0);
    expect(calls).toHaveLength(4);
    const done = screen.getByTestId('receipt-row');
    expect(done.getAttribute('data-state')).toBe('EXECUTED');
    expect(done.getAttribute('data-audit')).toBe('COMMITTED');
    fireEvent.click(within(done).getByRole('button', { name: /移除回执/ }));
    expect(screen.queryByTestId('receipt-row')).toBeNull();
  });

  it('a definitive answer stops the automatic probes early (KEY_REUSED)', async () => {
    vi.useFakeTimers();
    const fetchImpl = vi.fn<FetchLike>(async () => json({ origin: 'exec', outcome: 'KEY_REUSED' }));
    const ledger = new ReceiptLedger(memoryStorage());
    ledger.add(unknownReceipt());
    render(<ReceiptDock feed={new ReceiptFeed(ledger, { fetchImpl })} inline />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const row = screen.getByTestId('receipt-row');
    expect(row.getAttribute('data-state')).toBe('CONFLICT');
    expect(row.textContent).toContain('KEY_REUSED');
  });

  it('renders PRIOR_BOOT and VOID clearly; both are dismissable, unresolved UNKNOWN is not', () => {
    const ledger = new ReceiptLedger(memoryStorage());
    ledger.add({ ...unknownReceipt('web.prior'), audit_outcome: 'PRIOR_BOOT', audit_done: true });
    ledger.add({ ...unknownReceipt('web.void'), state: 'VOID' });
    ledger.add({ ...unknownReceipt('web.open'), audit_attempts: 3, audit_done: true });
    render(<ReceiptDock feed={new ReceiptFeed(ledger, { autoRecover: false })} inline />);
    const rows = screen.getAllByTestId('receipt-row');
    const byKey = (k: string) => rows.find((r) => r.textContent?.includes(k)) as HTMLElement;
    expect(byKey('web.prior').textContent).toContain('PRIOR_BOOT');
    expect(within(byKey('web.prior')).getByRole('button', { name: /移除回执/ })).toBeTruthy();
    expect(byKey('web.void').textContent).toContain('已作废');
    expect(within(byKey('web.void')).getByRole('button', { name: /移除回执/ })).toBeTruthy();
    expect(within(byKey('web.open')).queryByRole('button', { name: /移除回执/ })).toBeNull();
    expect(within(byKey('web.open')).getByTestId('receipt-check')).toBeTruthy();
  });

  it('voids receipts minted under another instance and adopts orphaned PENDING as UNKNOWN', () => {
    const storage = memoryStorage();
    const ledger = new ReceiptLedger(storage);
    ledger.add({ ...unknownReceipt('web.pending'), state: 'PENDING' });
    const feed = new ReceiptFeed(ledger, { autoRecover: false, adoptOrphanedPending: true });
    expect(feed.getSnapshot()[0]?.state).toBe('UNKNOWN');
    feed.voidMismatched({ web_instance: H32, build_id: H64, boot_seq: '8' });
    expect(feed.getSnapshot()[0]?.state).toBe('VOID');
  });

  it('never hides a voided receipt: the dock stays open, counts it, announces it and explains it', async () => {
    const ledger = new ReceiptLedger(memoryStorage());
    ledger.add(unknownReceipt('web.was-unknown'));
    const feed = new ReceiptFeed(ledger, { autoRecover: false });
    await renderLive(createHarness(), <ReceiptDock feed={feed} />);
    expect(screen.getByRole('button', { name: /回执 1/ }).getAttribute('aria-expanded')).toBe('true');
    act(() => feed.voidMismatched({ web_instance: H32, build_id: H64, boot_seq: '8' }));
    // No UNKNOWN is left, but the voided receipt keeps the dock expanded and visible.
    expect(screen.getByRole('button', { name: /回执 1/ }).getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByTestId('receipt-void-count').textContent).toBe('作废 1');
    expect(screen.getByTestId('receipt-void-status').getAttribute('role')).toBe('status');
    const row = screen.getByTestId('receipt-row');
    expect(row.getAttribute('data-state')).toBe('VOID');
    expect(within(row).getByTestId('receipt-void-note').textContent).toContain('原写操作可能已生效');
  });
});

// ---------------------------------------------------------------- ResumeManualDialog (double lock)

const PAUSE = { pause_id: 'p-1', pause_ver: '3' as VerStr, scope_key: 'ACCOUNT:acc1', kind: 'MANUAL' as const };
const PREVIEW_KEY = resumePreviewKey(PAUSE);

function preview(digest: string): ResumePreviewData {
  return {
    pause: { pause_id: 'p-1', kind: 'MANUAL', scope_key: 'ACCOUNT:acc1', pause_ver: '3' as VerStr },
    lifecycle_state: 'RUNNING',
    exec_state: 'LIVE',
    as_of_us: '1000000000' as never,
    complete: true,
    incomplete_reason: null,
    last_gate: false,
    evidence_digest: digest,
    other_pauses: [],
    paths: [],
  };
}

function checkReply(view: ResumePreviewData, match: boolean) {
  return json({
    origin: 'exec',
    meta: {
      key: PREVIEW_KEY,
      web_instance: H32,
      cache_epoch: '1',
      boot_seq: '7',
      ver: '99',
      as_of_us: '1000000000',
      age_ms: '0',
      stale: false,
      stale_reason: null,
    },
    digest_ok: true,
    match,
    view,
  });
}

async function openResume(h: Harness) {
  await renderLive(h, <ResumeManualDialog pause={PAUSE} onClose={() => undefined} />);
  await untilReady(h, PREVIEW_KEY);
  await waitFor(() => expect(screen.getByTestId('resume-pinned-digest').textContent).toContain('d1'));
  fireEvent.change(screen.getByLabelText(/原因/), { target: { value: 'operator-manual' } });
  fireEvent.click(screen.getByTestId('confirm-ack'));
  const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
  await waitFor(() => expect(submit.disabled).toBe(false));
  return submit;
}

describe('features/resume-manual ResumeManualDialog', () => {
  it('digest mismatch on the fresh re-read blocks resume-manual; the changed preview then needs re-review', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, [PREVIEW_KEY]: preview('d1'.repeat(16)) } });
    h.onPost = (url) => {
      if (url === '/api/actions/resume-preview') return checkReply(preview('d2'.repeat(16)), false);
      return json({ origin: 'exec', status: 'OK', result: null });
    };
    const submit = await openResume(h);
    const getsBefore = h.gets.filter((k) => k === PREVIEW_KEY).length;
    // The evidence changes on the exec side after the review, before any upd reaches this page.
    h.views[PREVIEW_KEY] = preview('d2'.repeat(16));
    fireEvent.click(submit);

    expect((await screen.findByTestId('confirm-lock-error')).textContent).toContain('预览已变化');
    const check = h.posts.find((p) => p.url === '/api/actions/resume-preview');
    expect(check?.body).toEqual({ pause_id: 'p-1', pause_ver: '3', expect_digest: 'd1'.repeat(16) });
    expect(h.posts.some((p) => p.url === '/api/actions/resume-manual')).toBe(false);
    // fence+1 re-read of the subscribed preview, which now carries the new digest.
    await waitFor(() => expect(h.gets.filter((k) => k === PREVIEW_KEY).length).toBeGreaterThan(getsBefore));
    await screen.findByTestId('resume-digest-changed');
    expect((screen.getByTestId('confirm-submit') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/证据摘要不同/)).toBeTruthy();

    fireEvent.click(screen.getByTestId('resume-rereview'));
    await waitFor(() => expect(screen.getByTestId('resume-pinned-digest').textContent).toContain('d2'));
    expect(screen.queryByTestId('resume-digest-changed')).toBeNull();
    expect((screen.getByTestId('confirm-ack') as HTMLInputElement).checked).toBe(false);
  });

  it('all checks pass → POST resume-manual with params free of require_kind / verify_audit_id', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, [PREVIEW_KEY]: preview('d1'.repeat(16)) } });
    const order: string[] = [];
    h.onPost = (url) => {
      order.push(url);
      if (url === '/api/actions/resume-preview') return checkReply(preview('d1'.repeat(16)), true);
      return json({ origin: 'exec', status: 'OK', result: null });
    };
    const submit = await openResume(h);
    fireEvent.click(submit);
    expect((await screen.findByTestId('confirm-result')).getAttribute('data-outcome')).toBe('EXECUTED');
    expect(order).toEqual(['/api/actions/resume-preview', '/api/actions/resume-manual']);
    const write = h.posts.find((p) => p.url === '/api/actions/resume-manual');
    expect(write?.body['scope_key']).toBe('ACCOUNT:acc1');
    expect(write?.body['params']).toEqual({ pause_id: 'p-1', pause_ver: '3', reason: 'operator-manual' });
  });

  it('a stale fresh re-read also blocks (no resume-manual)', async () => {
    const h = createHarness({ views: { runtime_info: RUNTIME_INFO, [PREVIEW_KEY]: preview('d1'.repeat(16)) } });
    h.onPost = (url) =>
      url === '/api/actions/resume-preview'
        ? json({
            origin: 'exec',
            digest_ok: true,
            match: true,
            view: preview('d1'.repeat(16)),
            meta: { key: PREVIEW_KEY, web_instance: H32, cache_epoch: '1', boot_seq: '7', ver: '9', as_of_us: '1', age_ms: '0', stale: true, stale_reason: 'LAGGING' },
          })
        : json({ origin: 'exec', status: 'OK', result: null });
    fireEvent.click(await openResume(h));
    expect((await screen.findByTestId('confirm-lock-error')).textContent).toContain('预览已过期');
    expect(h.posts.some((p) => p.url === '/api/actions/resume-manual')).toBe(false);
  });
});

// ---------------------------------------------------------------- CliCommandCard

describe('domain/CliCommandCard templates', () => {
  it('renders a lib/domain/cli template as plain <code>, highlights placeholders and announces the copy', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { container } = render(
      <CliCommandCard
        title="解除 SHUTDOWN 暂停 · CLI"
        spec={{ kind: 'resume', pause: { pause_id: 'p-9', pause_ver: '4', kind: 'SHUTDOWN', scope_key: 'GLOBAL' } }}
      />,
    );
    const cmd = 'qp admin resume --pause-id p-9 --pause-ver 4 --kind SHUTDOWN --scope GLOBAL --reason "<reason>"';
    expect(container.querySelector('code')?.textContent).toBe(cmd);
    expect(container.querySelector('code')?.querySelector('a, button, input')).toBeNull();
    expect(Array.from(container.querySelectorAll('.qp-cli-ph')).map((e) => e.textContent)).toEqual(['"<reason>"']);
    expect(container.textContent).toContain('复制非执行');
    fireEvent.click(screen.getByRole('button', { name: '复制命令' }));
    expect(writeText).toHaveBeenCalledWith(cmd);
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('已复制'));
  });
});
