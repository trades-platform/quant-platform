import type { ColumnDef } from '@tanstack/react-table';
import { Play, SquareTerminal } from 'lucide-react';

import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { PauseRow } from '@/types/wire';

import { DataTable } from './DataTable';
import { Num } from './Num';
import { ScopeBadge } from './ScopeBadge';
import { StatusDot, StatusPill } from './StatusPill';
import { WritePlaceholder } from './WritePlaceholder';

export function PauseKindBadge({ kind }: { kind: string }) {
  return kind === 'MANUAL' ? <StatusPill kind="WARN" text="MANUAL" /> : <StatusPill kind="DANGER" text={kind} />;
}

/** Release entry per pause: MANUAL is a web (Tier A) action, SHUTDOWN/EMERGENCY are CLI-only; none wired yet. */
function ReleaseCell({ pause }: { pause: PauseRow }) {
  if (pause.state !== 'ACTIVE') return <span className="qp-muted">—</span>;
  if (pause.kind === 'MANUAL') return <WritePlaceholder label="预览解除…" icon={Play} danger />;
  return <WritePlaceholder label={`${pause.kind} 解除（CLI）…`} icon={SquareTerminal} />;
}

export const PAUSE_COLUMNS: ColumnDef<PauseRow, unknown>[] = [
  { accessorKey: 'pause_id', header: 'pause_id', cell: (c) => <code>{c.row.original.pause_id}</code> },
  { accessorKey: 'scope_key', header: '范围', cell: (c) => <ScopeBadge scopeKey={c.row.original.scope_key} /> },
  { accessorKey: 'kind', header: '种类', cell: (c) => <PauseKindBadge kind={c.row.original.kind} /> },
  {
    accessorKey: 'pause_ver',
    header: 'ver',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.pause_ver} />,
  },
  {
    accessorKey: 'state',
    header: '状态',
    cell: (c) =>
      c.row.original.state === 'ACTIVE' ? (
        <StatusPill kind="MANUAL_HOLD" text="ACTIVE" />
      ) : (
        <StatusDot tone="muted" text={c.row.original.state} />
      ),
  },
  { accessorKey: 'reason', header: '原因', cell: (c) => <span className="qp-code-text">{c.row.original.reason}</span> },
  {
    id: 'verify',
    header: '核验审计',
    enableSorting: false,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.verify_audit_id ?? null} />,
  },
  {
    accessorKey: 'created_us',
    header: '创建',
    sortingFn: decSortingFn,
    cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.created_us)}</span>,
  },
  { id: 'release', header: '解除', enableSorting: false, cell: (c) => <ReleaseCell pause={c.row.original} /> },
];

export function PauseTable({ rows, stale, label }: { rows: readonly PauseRow[]; stale: boolean; label: string }) {
  return (
    <DataTable data={rows} columns={PAUSE_COLUMNS} getRowId={(p) => p.pause_id} label={label} stale={stale} />
  );
}
