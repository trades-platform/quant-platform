import type { ColumnDef } from '@tanstack/react-table';
import { Play } from 'lucide-react';
import { createContext, useContext } from 'react';

import { useWriteGate } from '@/hooks/useWriteGate';
import { pauseKindText, statusText } from '@/lib/domain';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { PauseRow } from '@/types/wire';

import { CliCommandCard, type CliCommandSpec } from './CliCommandCard';
import { DataTable } from './DataTable';
import { Num } from './Num';
import { ScopeBadge } from './ScopeBadge';
import { StatusDot, StatusPill } from './StatusPill';
import { WriteButton } from './WriteButton';

export function PauseKindBadge({ kind }: { kind: string }) {
  return <StatusPill kind={kind === 'MANUAL' ? 'WARN' : 'DANGER'} text={pauseKindText(kind)} />;
}

const ResumeContext = createContext<((pause: PauseRow) => void) | null>(null);

function ManualRelease({ pause, onResume }: { pause: PauseRow; onResume: (pause: PauseRow) => void }) {
  const gate = useWriteGate({ action: 'resume-manual', scopeKey: pause.scope_key });
  return (
    <WriteButton
      label="预览解除…"
      icon={Play}
      danger
      gate={gate}
      onClick={() => onResume(pause)}
      testId={`resume-${pause.pause_id}`}
    />
  );
}

/** Release entry per pause: MANUAL opens the Tier A double-lock dialog; SHUTDOWN/EMERGENCY are CLI-only (no button). */
function ReleaseCell({ pause }: { pause: PauseRow }) {
  const onResume = useContext(ResumeContext);
  if (pause.state !== 'ACTIVE') return <span className="qp-muted">—</span>;
  if (pause.kind === 'MANUAL') {
    return onResume ? <ManualRelease pause={pause} onResume={onResume} /> : <span className="qp-muted">—</span>;
  }
  return <span className="qp-muted">仅主机 CLI（命令见表下）</span>;
}

/**
 * CLI-only release of a SHUTDOWN/EMERGENCY pause: first `shutdown-verify` attaches the drain double-scan audit,
 * then `resume --kind <KIND> --verify-audit-id <id>` (the pause_ver changes after verify, so step 2 is only
 * shown once the verify audit is on the row).
 */
export function pauseCliSpec(pause: PauseRow): { readonly title: string; readonly spec: CliCommandSpec } | null {
  if (pause.state !== 'ACTIVE' || pause.kind === 'MANUAL') return null;
  const verified = pause.verify_audit_id !== null && pause.verify_audit_id !== undefined;
  if (!verified) {
    return {
      title: `核验 ${pause.kind} 暂停 ${pause.pause_id}（第 1 步，仅主机 CLI）`,
      spec: { kind: 'shutdown-verify', pause: { pause_id: pause.pause_id, pause_ver: pause.pause_ver } },
    };
  }
  return {
    title: `解除 ${pause.kind} 暂停 ${pause.pause_id}（仅主机 CLI）`,
    spec: {
      kind: 'resume',
      pause: {
        pause_id: pause.pause_id,
        pause_ver: pause.pause_ver,
        kind: pause.kind,
        verify_audit_id: pause.verify_audit_id,
        scope_key: pause.scope_key,
      },
    },
  };
}

export const PAUSE_COLUMNS: ColumnDef<PauseRow, unknown>[] = [
  { accessorKey: 'pause_id', header: 'pause_id', cell: (c) => <code>{c.row.original.pause_id}</code> },
  { accessorKey: 'scope_key', header: '范围', cell: (c) => <ScopeBadge scopeKey={c.row.original.scope_key} /> },
  { accessorKey: 'kind', header: '种类', cell: (c) => <PauseKindBadge kind={c.row.original.kind} /> },
  {
    accessorKey: 'pause_ver',
    header: '版本',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.pause_ver} />,
  },
  {
    accessorKey: 'state',
    header: '状态',
    cell: (c) =>
      c.row.original.state === 'ACTIVE' ? (
        <StatusPill kind="MANUAL_HOLD" text={statusText('ACTIVE')} />
      ) : (
        <StatusDot tone="muted" text={statusText(c.row.original.state)} />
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

export function PauseTable({
  rows,
  stale,
  label,
  onResume,
}: {
  rows: readonly PauseRow[];
  stale: boolean;
  label: string;
  /** Opens the page-level Tier A resume dialog for a MANUAL pause (kept outside the table so it survives row churn). */
  onResume?: (pause: PauseRow) => void;
}) {
  const cli = rows.flatMap((p) => {
    const c = pauseCliSpec(p);
    return c ? [{ id: p.pause_id, ...c }] : [];
  });
  return (
    <ResumeContext.Provider value={onResume ?? null}>
      <DataTable data={rows} columns={PAUSE_COLUMNS} getRowId={(p) => p.pause_id} label={label} stale={stale} />
      {cli.length > 0 ? (
        <div className="qp-cli-stack" data-testid="pause-cli">
          {cli.map((c) => (
            <CliCommandCard key={c.id} title={c.title} spec={c.spec} />
          ))}
        </div>
      ) : null}
    </ResumeContext.Provider>
  );
}
