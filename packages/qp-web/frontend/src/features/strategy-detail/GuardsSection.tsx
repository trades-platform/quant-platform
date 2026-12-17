import type { ColumnDef } from '@tanstack/react-table';
import { ScrollText, ShieldAlert, SquareTerminal } from 'lucide-react';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { ScopeBadge } from '@/components/domain/ScopeBadge';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { AuditEntryRow, BarrierRow, PauseRow } from '@/types/wire';

import { DetailSection, Kv } from './Kv';
import { strategyPauses } from './SummarySection';
import type { StrategyDetailData } from './useStrategyDetail';

const PAUSE_COLUMNS: ColumnDef<PauseRow, unknown>[] = [
  { id: 'id', header: 'pause_id', enableSorting: false, cell: (c) => <code className="font-mono">{c.row.original.pause_id}</code> },
  {
    id: 'kind',
    header: '种类',
    enableSorting: false,
    cell: (c) => <StatusPill kind={c.row.original.kind === 'MANUAL' ? 'WARN' : 'DANGER'} text={c.row.original.kind} />,
  },
  { id: 'scope', header: '范围', enableSorting: false, cell: (c) => <ScopeBadge scopeKey={c.row.original.scope_key} /> },
  {
    id: 'ver',
    header: '版本',
    accessorFn: (p) => p.pause_ver,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.pause_ver} />,
  },
  { id: 'reason', header: '原因', enableSorting: false, cell: (c) => <span className="text-xs">{c.row.original.reason}</span> },
  { id: 'since', header: '起始', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.created_us)}</span> },
];

const BARRIER_COLUMNS: ColumnDef<BarrierRow, unknown>[] = [
  {
    id: 'id',
    header: '屏障',
    accessorFn: (b) => b.barrier_id,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.barrier_id} />,
  },
  {
    id: 'scope',
    header: '账户 / 标的',
    enableSorting: false,
    cell: (c) => (
      <span className="font-mono">
        {c.row.original.account_id}
        {c.row.original.symbol ? ` · ${c.row.original.symbol}` : ''}
      </span>
    ),
  },
  {
    id: 'state',
    header: '状态',
    enableSorting: false,
    cell: (c) =>
      c.row.original.state === 'MANUAL_HOLD' ? (
        <StatusPill kind="MANUAL_HOLD" text="MANUAL_HOLD" />
      ) : (
        <span className="font-mono text-xs">{c.row.original.state}</span>
      ),
  },
  { id: 'reason', header: '原因', enableSorting: false, cell: (c) => <span className="text-xs">{c.row.original.reason}</span> },
  { id: 'since', header: '起始', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.created_us)}</span> },
];

const AUDIT_COLUMNS: ColumnDef<AuditEntryRow, unknown>[] = [
  {
    id: 'ts',
    header: '时间',
    accessorFn: (a) => a.ts_us,
    sortingFn: decSortingFn,
    cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.ts_us)}</span>,
  },
  { id: 'action', header: '动作', enableSorting: false, cell: (c) => <span className="font-mono font-semibold">{c.row.original.action}</span> },
  { id: 'scope', header: '范围', enableSorting: false, cell: (c) => <ScopeBadge scopeKey={c.row.original.scope_key} /> },
  {
    id: 'result',
    header: '结果',
    enableSorting: false,
    cell: (c) => {
      const code = c.row.original.result_code;
      return code === 'OK' || code === 'ACCEPTED' ? <StatusDot tone="ok" text={code} /> : <StatusPill kind="DANGER" text={code} />;
    },
  },
  { id: 'user', header: '操作者', enableSorting: false, cell: (c) => <span className="text-xs">{c.row.original.os_user}</span> },
  { id: 'rk', header: '请求键', enableSorting: false, cell: (c) => <code className="font-mono text-xs">{c.row.original.request_key.slice(0, 18)}</code> },
];

const pauseId = (p: PauseRow) => p.pause_id;
const barrierId = (b: BarrierRow) => b.barrier_id;
const auditId = (a: AuditEntryRow) => a.audit_id;

export function GuardsSection({ d }: { d: StrategyDetailData }) {
  const pauses = strategyPauses(d);
  const acct = new Set(d.accounts);
  const barriers = (d.barriers.data?.barriers ?? []).filter((b) => acct.has(b.account_id));
  const child = (d.ri.data?.children ?? []).find((c) => c.kind === 'strategy' && c.name === d.sid) ?? null;

  return (
    <DetailSection num="05" id="guards" title="暂停、屏障、审计与退出记录" icon={<UiIcon icon={ShieldAlert} size={16} />}>
      <h3 className="m-0 text-[13px] font-semibold">覆盖本策略的生效暂停（STRATEGY / BOOK / GLOBAL）</h3>
      <DataTable
        data={pauses}
        columns={PAUSE_COLUMNS}
        getRowId={pauseId}
        label="生效暂停"
        stale={d.rq.stale && d.rq.meta !== null}
        emptyText={d.rq.meta === null ? '正在读取 risk_and_queues…' : '没有覆盖本策略的生效暂停。'}
      />

      <h3 className="m-0 text-[13px] font-semibold">本策略账户上的屏障</h3>
      <DataTable
        data={barriers}
        columns={BARRIER_COLUMNS}
        getRowId={barrierId}
        label="账户屏障"
        stale={d.barriers.stale && d.barriers.meta !== null}
        emptyText={d.accounts.length === 0 ? '子账本中没有该策略的账户。' : '本策略账户上没有屏障。'}
      />

      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={ScrollText} size={16} />
        <span>审计（STRATEGY:{d.sid}）</span>
      </h3>
      <DataTable
        data={d.audit.data?.items ?? []}
        columns={AUDIT_COLUMNS}
        getRowId={auditId}
        label="策略审计"
        stale={d.audit.stale && d.audit.meta !== null}
        initialSorting={[{ id: 'ts', desc: true }]}
        emptyText={d.audit.meta === null ? '正在读取 audit_tail…' : '该范围没有审计记录。'}
      />

      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={SquareTerminal} size={16} />
        <span>退出与崩溃记录</span>
      </h3>
      <Kv
        label="退出与崩溃记录"
        rows={[
          { k: '会话退出码', v: <Num value={d.ses?.process.exit_code} /> },
          { k: '最近退出原因', v: child?.last_exit_reason ?? '—' },
          { k: '上次运行退出', v: d.cat?.last_run?.prev_exit ?? '—' },
          { k: '停止原因', v: d.cat?.stop_reason ?? '—' },
        ]}
      />
      <p className="m-0 text-xs text-[var(--fg-3)]" data-testid="crash-log-note">
        崩溃日志尾部：当前视图不供给（qp-exec 未提供策略进程日志视图），请在主机上查看该 run_id 的日志文件。
      </p>
    </DetailSection>
  );
}
