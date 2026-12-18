import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ColumnDef } from '@tanstack/react-table';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';

import { decSortingFn } from '@/lib/num';

import { CliCommandCard, splitPlaceholders } from './CliCommandCard';
import { ConfirmWrite, type ConfirmTier } from './ConfirmWrite';
import { DataTable } from './DataTable';
import { resolveFrameState, ViewFrame, type FrameInput, type FrameState } from './ViewFrame';

// ---------------------------------------------------------------- DataTable

interface Row {
  readonly id: string;
  readonly qty: string | null;
  readonly note: string;
}

const cellRenders = new Map<string, number>();

function CountingCell({ row }: { row: Row }) {
  cellRenders.set(row.id, (cellRenders.get(row.id) ?? 0) + 1);
  return <span>{row.note}</span>;
}

const COLUMNS: ColumnDef<Row, string | null>[] = [
  { accessorKey: 'id', header: 'ID', enableSorting: false },
  { accessorKey: 'qty', header: '数量', sortingFn: decSortingFn, meta: { numeric: true } },
  { id: 'note', header: '备注', enableSorting: false, cell: (c) => <CountingCell row={c.row.original} /> },
];

const rowsOf = (n: number, note = 'x'): Row[] =>
  Array.from({ length: n }, (_, i) => ({ id: `r${i}`, qty: `${i}`, note }));

const renderedIds = (container: HTMLElement) =>
  Array.from(container.querySelectorAll('tbody tr[data-row-id]')).map((tr) => tr.getAttribute('data-row-id'));

describe('domain/DataTable', () => {
  it('does not re-render unchanged rows across 10 unrelated updates (business rowId + reconcileRows)', () => {
    const { rerender } = render(<DataTable data={rowsOf(5)} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    cellRenders.clear();
    for (let i = 0; i < 10; i += 1) {
      // Fresh objects every time (as after a new snapshot); only r2 really changes.
      const next = rowsOf(5).map((r) => (r.id === 'r2' ? { ...r, note: `v${i}` } : { ...r }));
      rerender(<DataTable data={next} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    }
    expect(cellRenders.get('r2')).toBe(10);
    for (const id of ['r0', 'r1', 'r3', 'r4']) expect(cellRenders.get(id) ?? 0).toBe(0);
  });

  it('virtualises above 40 rows and keeps aria-rowcount for the full set', () => {
    const small = render(<DataTable data={rowsOf(40)} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    expect(renderedIds(small.container)).toHaveLength(40);
    small.unmount();

    // jsdom has no layout: give the scroll viewport a 480px (15-row) height like the browser would.
    const desc = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
    Object.defineProperty(Element.prototype, 'clientHeight', {
      configurable: true,
      get(this: HTMLElement) {
        return this.classList.contains('qp-dt-scroll') ? 480 : 0;
      },
    });
    try {
      const big = render(<DataTable data={rowsOf(500)} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
      const shown = renderedIds(big.container);
      expect(shown.length).toBeGreaterThanOrEqual(15);
      expect(shown.length).toBeLessThanOrEqual(15 + 2 * 8);
      expect(shown[0]).toBe('r0');
      expect(big.container.querySelector('table')?.getAttribute('aria-rowcount')).toBe('501');
      expect(big.container.querySelector('.qp-dt')?.getAttribute('data-virtual')).toBe('true');
      // Spacer rows stand in for the off-screen 32px rows.
      const pad = big.container.querySelector<HTMLTableCellElement>('.qp-dt-pad td');
      expect(pad?.style.height).toBe(`${(500 - shown.length) * 32}px`);
    } finally {
      if (desc) Object.defineProperty(Element.prototype, 'clientHeight', desc);
    }
  });

  it('sorts decimal-string columns exactly with decSortingFn (beyond 2^53, null last)', () => {
    const data: Row[] = [
      { id: 'a', qty: '9007199254740993', note: '' },
      { id: 'b', qty: null, note: '' },
      { id: 'c', qty: '9007199254740992', note: '' },
      { id: 'd', qty: '10', note: '' },
    ];
    const { container } = render(<DataTable data={data} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    fireEvent.click(screen.getByRole('button', { name: /数量/ }));
    expect(renderedIds(container)).toEqual(['d', 'c', 'a', 'b']);
    expect(screen.getByRole('columnheader', { name: /数量/ }).getAttribute('aria-sort')).toBe('ascending');
  });

  it('keeps null decimals at the bottom when sorted descending too', () => {
    const data: Row[] = [
      { id: 'a', qty: '5', note: '' },
      { id: 'b', qty: null, note: '' },
      { id: 'c', qty: '9007199254740993', note: '' },
      { id: 'n', qty: 'not-a-number', note: '' },
      { id: 'd', qty: '-1', note: '' },
    ];
    const { container } = render(<DataTable data={data} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    const sortBtn = screen.getByRole('button', { name: /数量/ });
    fireEvent.click(sortBtn);
    expect(renderedIds(container).slice(0, 3)).toEqual(['d', 'a', 'c']);
    expect(renderedIds(container).slice(3).sort()).toEqual(['b', 'n']);
    fireEvent.click(sortBtn);
    expect(screen.getByRole('columnheader', { name: /数量/ }).getAttribute('aria-sort')).toBe('descending');
    expect(renderedIds(container).slice(0, 3)).toEqual(['c', 'a', 'd']);
    expect(renderedIds(container).slice(3).sort()).toEqual(['b', 'n']);
  });

  it('flips LIVE↔STALE without unmounting the <table>', () => {
    const { container, rerender } = render(<DataTable data={rowsOf(3)} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    const table = container.querySelector('table');
    rerender(<DataTable data={rowsOf(3)} columns={COLUMNS} getRowId={(r) => r.id} label="t" stale />);
    expect(container.querySelector('table')).toBe(table);
    expect(container.querySelector('.qp-dt')?.getAttribute('data-state')).toBe('stale');
    rerender(<DataTable data={rowsOf(3)} columns={COLUMNS} getRowId={(r) => r.id} label="t" />);
    expect(container.querySelector('table')).toBe(table);
  });

  it('locks the reading anchor on a newest-first stream and offers "↑ 新增 N 条"', () => {
    const stream = (ids: string[]) => ids.map((id) => ({ id, qty: '1', note: id }));
    const { container, rerender } = render(
      <DataTable data={stream(['c', 'b', 'a'])} columns={COLUMNS} getRowId={(r) => r.id} label="t" reverseStream />,
    );
    const scroller = container.querySelector('.qp-dt-scroll') as HTMLDivElement;
    let top = 100;
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => top,
      set: (v: number) => {
        top = v;
      },
    });
    rerender(
      <DataTable data={stream(['e', 'd', 'c', 'b', 'a'])} columns={COLUMNS} getRowId={(r) => r.id} label="t" reverseStream />,
    );
    expect(top).toBe(164);
    fireEvent.click(screen.getByRole('button', { name: '↑ 新增 2 条' }));
    expect(top).toBe(0);
    expect(screen.queryByRole('button', { name: /新增/ })).toBeNull();

    // At the top, new rows simply appear: no anchor shift and no badge.
    rerender(
      <DataTable data={stream(['f', 'e', 'd', 'c', 'b', 'a'])} columns={COLUMNS} getRowId={(r) => r.id} label="t" reverseStream />,
    );
    expect(top).toBe(0);
    expect(screen.queryByRole('button', { name: /新增/ })).toBeNull();
  });
});

// ---------------------------------------------------------------- ConfirmWrite

function renderConfirm(tier: ConfirmTier, over: Partial<Parameters<typeof ConfirmWrite>[0]> = {}) {
  const onConfirm = vi.fn();
  const onCancel = vi.fn();
  render(
    <ConfirmWrite
      open
      tier={tier}
      title="解除 MANUAL 暂停 p-17"
      scopeKey="ACCOUNT:acc1"
      summary="只解除这一条暂停。"
      confirmLabel="确认解除"
      onConfirm={onConfirm}
      onCancel={onCancel}
      testId="cw"
      {...over}
    />,
  );
  return { onConfirm, onCancel, dialog: screen.getByTestId('cw') as HTMLDialogElement };
}

describe('domain/ConfirmWrite', () => {
  it('tier A: 3px danger strip marker, 「开门」 badge, scope echo and initial focus on 「取消」', () => {
    const { dialog } = renderConfirm('A');
    expect(dialog.open).toBe(true);
    expect(dialog.getAttribute('data-tier')).toBe('A');
    expect(within(dialog).getByText('开门')).toBeTruthy();
    expect(within(dialog).getByText('ACCOUNT')).toBeTruthy();
    expect(within(dialog).getByText('acc1')).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByTestId('confirm-cancel'));
  });

  it('Enter never confirms (reason input or the confirm button itself)', () => {
    const { onConfirm } = renderConfirm('A');
    const reason = screen.getByLabelText(/原因/);
    fireEvent.change(reason, { target: { value: 'operator-manual' } });
    fireEvent.click(screen.getByTestId('confirm-ack'));
    const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(false);

    expect(fireEvent.keyDown(reason, { key: 'Enter' })).toBe(false);
    expect(fireEvent.keyDown(submit, { key: 'Enter' })).toBe(false);
    expect(onConfirm).not.toHaveBeenCalled();
    // Enter on 「取消」 keeps its native meaning.
    expect(fireEvent.keyDown(screen.getByTestId('confirm-cancel'), { key: 'Enter' })).toBe(true);

    fireEvent.click(submit);
    expect(onConfirm).toHaveBeenCalledWith({ reason: 'operator-manual' });
  });

  it('tier A needs a valid ShortStr reason and the risk acknowledgement; the reason is shown', () => {
    renderConfirm('A');
    const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    expect(screen.getByText(/请填写原因/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/原因/), { target: { value: ' bad' } });
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/原因/), { target: { value: 'ok-reason' } });
    expect(screen.getByText('请先勾选风险知情')).toBeTruthy();
    fireEvent.click(screen.getByTestId('confirm-ack'));
    expect(submit.disabled).toBe(false);
  });

  it('a gate reason keeps confirm disabled and is linked via aria-describedby', () => {
    renderConfirm('C', { disabledReason: '控制台已断开' });
    const submit = screen.getByTestId('confirm-submit');
    expect((submit as HTMLButtonElement).disabled).toBe(true);
    expect(document.getElementById(submit.getAttribute('aria-describedby') ?? '')?.textContent).toBe('控制台已断开');
  });

  it('Esc cancels', () => {
    const { onCancel } = renderConfirm('B');
    expect(document.activeElement).toBe(screen.getByTestId('confirm-cancel'));
    fireEvent.keyDown(screen.getByTestId('confirm-cancel'), { key: 'Escape' });
    expect(onCancel).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------- ViewFrame

const BASE: FrameInput = { status: 'ready', transport: 'stream', execState: 'live' };

describe('domain/ViewFrame', () => {
  it('resolves the state with a fixed precedence', () => {
    const cases: [Partial<FrameInput>, FrameState][] = [
      [{}, 'ready'],
      [{ isEmpty: true }, 'empty'],
      [{ status: 'loading' }, 'loading'],
      [{ status: 'error' }, 'error'],
      [{ status: 'stale' }, 'stale'],
      [{ status: 'subs-clipped' }, 'subs-clipped'],
      [{ execState: 'not_running', status: 'stale' }, 'offline'],
      [{ execState: 'lost' }, 'offline'],
      [{ transport: 'dead', execState: 'lost' }, 'disconnected'],
      [{ transport: 'capacity', status: 'loading' }, 'capacity'],
      [{ missingCapability: 'resume_preview', transport: 'dead' }, 'capability'],
    ];
    for (const [over, want] of cases) expect(resolveFrameState({ ...BASE, ...over })).toBe(want);
  });

  const frame = (state: FrameState, extra: Partial<Parameters<typeof ViewFrame>[0]> = {}, child: ReactNode = <table data-testid="tbl" />) =>
    render(
      <MemoryRouter>
        <ViewFrame viewKey="account_gates" state={state} hasData sampleUs="1765951234567000" {...extra}>
          {child}
        </ViewFrame>
      </MemoryRouter>,
    );

  const section = () => document.querySelector('[data-view-key="account_gates"]') as HTMLElement;

  it.each([
    ['loading', { hasData: false }, null],
    ['empty', { emptyText: '当前筛选下没有活动单' }, '当前筛选下没有活动单'],
    ['error', { hasData: false, errorCode: 'E_VIEW_PENDING' }, 'E_VIEW_PENDING'],
    ['stale', { staleReason: 'LAGGING' }, 'STALE · LAGGING'],
    ['subs-clipped', {}, '未订阅（超出上限）'],
    ['offline', { execState: 'not_running' }, '未运行'],
    ['disconnected', {}, '控制台已断开'],
    ['capacity', {}, '已有 4 个控制台窗口在线'],
    ['capability', { capability: { name: 'resume_preview' } }, '未声明 resume_preview'],
  ] as const)('renders %s with data-view-key/data-state and its wording', (state, extra, text) => {
    frame(state, extra);
    expect(section().getAttribute('data-state')).toBe(state);
    if (text) expect(section().textContent).toContain(text);
  });

  it('loading is aria-busy with a fixed-height skeleton, then names the source after 5s', () => {
    vi.useFakeTimers();
    try {
      frame('loading', { hasData: false });
      expect(section().getAttribute('aria-busy')).toBe('true');
      expect(section().querySelector('.qp-skeleton')).not.toBeNull();
      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(section().textContent).toContain('等待首次快照 · 本机 qp-web');
    } finally {
      vi.useRealTimers();
    }
  });

  it('error is announced once via role=alert and keeps the code', () => {
    frame('error', { hasData: false, errorCode: 'E_BAD_KEY', onRetry: () => undefined });
    expect(within(section()).getByRole('alert').textContent).toContain('E_BAD_KEY');
    expect(within(section()).getByRole('button', { name: '重试' })).toBeTruthy();
  });

  it('hold and hold+stale keep the MANUAL_HOLD banner outside the STALE boundary', () => {
    frame('ready', { hold: { holds: 2, pauses: 1 } });
    expect(section().getAttribute('data-hold')).toBe('true');
    const banner = screen.getByTestId('manual-hold-banner');
    expect(banner.closest('.qp-stale-boundary')).toBeNull();
    expect(section().querySelector('.qp-stale-boundary')?.getAttribute('data-stale')).toBe('false');
  });

  it('hold+stale: banner stays complete outside while the data is framed STALE with its sample time', () => {
    frame('stale', { hold: { holds: 1, pauses: 0 } });
    const banner = screen.getByTestId('manual-hold-banner');
    expect(banner.closest('.qp-stale-boundary')).toBeNull();
    expect(banner.textContent).toContain('MANUAL_HOLD 1');
    const boundary = section().querySelector('.qp-stale-boundary') as HTMLElement;
    expect(boundary.getAttribute('data-stale')).toBe('true');
    expect(boundary.textContent).toMatch(/最近样本 \d\d:\d\d:\d\d\.\d{3}/);
    expect(boundary.contains(screen.getByTestId('tbl'))).toBe(true);
  });

  it('stale with an empty snapshot says "最近已知为空（已过期）"', () => {
    frame('stale', { empty: true });
    expect(section().textContent).toContain('最近已知为空（已过期）');
  });

  it('switching ready→stale→ready keeps the same child DOM (no remount)', () => {
    const { rerender } = frame('ready');
    const tbl = screen.getByTestId('tbl');
    for (const state of ['stale', 'subs-clipped', 'offline', 'ready'] as const) {
      rerender(
        <MemoryRouter>
          <ViewFrame viewKey="account_gates" state={state} hasData sampleUs="1765951234567000">
            <table data-testid="tbl" />
          </ViewFrame>
        </MemoryRouter>,
      );
      expect(screen.getByTestId('tbl')).toBe(tbl);
    }
  });
});

// ---------------------------------------------------------------- CliCommandCard

describe('domain/CliCommandCard', () => {
  it('highlights placeholders, keeps the command as plain text and copies without executing', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const cmd = 'qp admin resume --pause-id p-1 --reason "<reason>"';
    expect(splitPlaceholders(cmd).filter((p) => p.ph).map((p) => p.text)).toEqual(['"<reason>"']);
    const { container } = render(<CliCommandCard title="CLI" command={cmd} />);
    expect(container.querySelector('code')?.textContent).toBe(cmd);
    expect(container.querySelector('.qp-cli-ph')?.textContent).toBe('"<reason>"');
    fireEvent.click(screen.getByRole('button', { name: '复制命令' }));
    expect(writeText).toHaveBeenCalledWith(cmd);
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('已复制'));
  });
});
