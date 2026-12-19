import type { ColumnDef } from '@tanstack/react-table';
import { Link } from 'react-router';

import { accountHref, statusText } from '@/lib/domain';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { BarrierRow } from '@/types/wire';

import { DataTable } from './DataTable';
import { Num } from './Num';
import { StatusDot, StatusPill } from './StatusPill';

/** A barrier stays open until VERIFIED; only the host CLI closes it. */
export function isOpenBarrier(b: Pick<BarrierRow, 'state'>): boolean {
  return b.state !== 'VERIFIED';
}

export function BarrierStateBadge({ state }: { state: string }) {
  if (state === 'MANUAL_HOLD') return <StatusPill kind="MANUAL_HOLD" text={statusText('MANUAL_HOLD')} />;
  if (state === 'VERIFIED') return <StatusDot tone="muted" text="已闭合" />;
  return <StatusPill kind="WARN" text={statusText(state)} />;
}

export const BARRIER_COLUMNS: ColumnDef<BarrierRow, unknown>[] = [
  {
    accessorKey: 'barrier_id',
    header: '#',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.barrier_id} />,
  },
  {
    accessorKey: 'account_id',
    header: '账户',
    cell: (c) => (
      <Link to={accountHref(c.row.original.account_id)} className="qp-inline-link">
        {c.row.original.account_id}
      </Link>
    ),
  },
  {
    id: 'scope',
    header: '范围',
    accessorFn: (b) => (b.scope_level === 'SYMBOL' ? b.symbol : 'ACCOUNT'),
    cell: (c) => (c.row.original.scope_level === 'SYMBOL' ? <code>{c.row.original.symbol}</code> : '整个账户'),
  },
  { accessorKey: 'state', header: '状态', cell: (c) => <BarrierStateBadge state={c.row.original.state} /> },
  {
    accessorKey: 'state_ver',
    header: '状态版本',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.state_ver} />,
  },
  { accessorKey: 'reason', header: '原因', cell: (c) => <span className="qp-code-text">{c.row.original.reason}</span> },
  {
    accessorKey: 'created_us',
    header: '创建',
    sortingFn: decSortingFn,
    cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.created_us)}</span>,
  },
];

export function BarrierTable({ rows, stale, label }: { rows: readonly BarrierRow[]; stale: boolean; label: string }) {
  return (
    <DataTable
      data={rows}
      columns={BARRIER_COLUMNS}
      getRowId={(b) => b.barrier_id}
      label={label}
      stale={stale}
    />
  );
}
