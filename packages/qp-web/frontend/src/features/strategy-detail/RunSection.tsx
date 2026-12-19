import type { ColumnDef } from '@tanstack/react-table';
import { CalendarClock } from 'lucide-react';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { StatusPill, type PillKind } from '@/components/domain/StatusPill';
import { TriggerPlanPanel } from '@/components/domain/TriggerPlanPanel';
import { UiIcon } from '@/components/ui/UiIcon';
import { statusText } from '@/lib/domain';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { LongOperationRow } from '@/types/wire';

import { DetailSection, Kv } from './Kv';
import type { StrategyDetailData } from './useStrategyDetail';

const OP_KIND: Record<string, PillKind> = {
  SUCCEEDED: 'OK',
  FAILED: 'DANGER',
  CANCELLED: 'DISABLED',
  RUNNING: 'WARN',
  PENDING: 'WARN',
};

const OP_COLUMNS: ColumnDef<LongOperationRow, unknown>[] = [
  {
    id: 'created',
    header: '发起',
    accessorFn: (o) => o.created_us,
    sortingFn: decSortingFn,
    cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.created_us)}</span>,
  },
  { id: 'action', header: '动作', enableSorting: false, cell: (c) => <span className="font-mono font-semibold">{c.row.original.action}</span> },
  {
    id: 'state',
    header: '状态 · 阶段',
    enableSorting: false,
    cell: (c) => (
      <StatusPill kind={OP_KIND[c.row.original.state] ?? 'UNOBSERVED'} text={`${c.row.original.state} · ${c.row.original.phase}`} />
    ),
  },
  { id: 'reason', header: '原因', enableSorting: false, cell: (c) => <span className="text-xs">{c.row.original.reason ?? '—'}</span> },
  {
    id: 'finished',
    header: '结束',
    enableSorting: false,
    cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.finished_us)}</span>,
  },
  { id: 'opid', header: 'operation_id', enableSorting: false, cell: (c) => <code className="font-mono text-xs">{c.row.original.operation_id}</code> },
];

const opId = (o: LongOperationRow) => o.operation_id;

export function RunSection({ d }: { d: StrategyDetailData }) {
  const { ses } = d;
  const history = (d.allOps.data?.items ?? []).filter((o) => o.strategy_id === d.sid);
  const child = (d.ri.data?.children ?? []).find((c) => c.kind === 'strategy' && c.name === d.sid) ?? null;

  return (
    <DetailSection num="03" id="run" title="触发计划与运行会话" icon={<UiIcon icon={CalendarClock} size={16} />}>
      <TriggerPlanPanel plan={ses?.plan_summary} counters={ses?.triggers} planHash={ses?.plan_hash} />

      {ses ? (
        <Kv
          label="运行会话"
          rows={[
            { k: 'PID', v: <Num value={ses.process.pid} /> },
            { k: 'run_id', v: ses.process.run_id ?? '—' },
            { k: '租约 conn_gen', v: ses.lease_conn_gen ?? '—' },
            { k: '宿主状态', v: ses.host_state ?? '—' },
            { k: '激活代次（会话）', v: <Num value={ses.active_generation} /> },
            { k: '事件循环延迟 ms', v: <Num value={ses.loop_lag_ms} /> },
            { k: '数据延迟 ms', v: <Num value={ses.data_lag_ms} /> },
            {
              k: '链路背压 hi / lo',
              v: ses.link ? (
                <>
                  <Num value={ses.link.hi_queue} /> / <Num value={ses.link.lo_coalesced} />
                </>
              ) : (
                '—'
              ),
            },
            { k: 'api_version', v: <Num value={ses.api_version} /> },
            { k: '退出码', v: <Num value={ses.process.exit_code} /> },
          ]}
        />
      ) : (
        <p className="qp-empty-line m-0">strategy_sessions 中没有该策略的会话行（进程未登记或未观测）。</p>
      )}

      {child ? (
        <p className="m-0 text-[13px] text-[var(--fg-2)]" data-testid="child-proc">
          执行根子进程：<span>{statusText(child.proc_state)}</span> · 启动 {fmtTsUs(child.started_us)}
          {child.last_exit_reason ? ` · 最近退出原因 ${child.last_exit_reason}` : ''}
        </p>
      ) : null}

      <h3 className="m-0 text-[13px] font-semibold">进程与长动作历史</h3>
      <DataTable
        data={history}
        columns={OP_COLUMNS}
        getRowId={opId}
        label="长动作历史"
        stale={d.allOps.stale && d.allOps.meta !== null}
        initialSorting={[{ id: 'created', desc: true }]}
        emptyText="operations 视图中没有该策略的长动作记录。"
      />
    </DetailSection>
  );
}
