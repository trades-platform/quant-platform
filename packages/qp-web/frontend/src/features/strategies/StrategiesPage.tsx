import type { ColumnDef } from '@tanstack/react-table';
import { ChevronRight, ListTodo, Plus, TriangleAlert, Workflow } from 'lucide-react';
import { useMemo } from 'react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { STRATEGY_NEW_HREF, strategyDeployHref, strategyHref } from '@/lib/domain';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type {
  BaselinesData,
  LongOperationRow,
  OperationsData,
  RiskAndQueuesData,
  RuntimeInfoData,
  StrategyCatalogData,
  StrategyCatalogItem,
  StrategySessionRow,
  StrategySessionsData,
} from '@/types/wire';

import { LastRunPanel } from './LastRunPanel';
import { SectionBoundary } from './SectionBoundary';

export interface StrategyRow {
  readonly strategy_id: string;
  readonly cat: StrategyCatalogItem;
  readonly ses: StrategySessionRow | null;
  readonly op: LongOperationRow | null;
}

/** Desired-vs-observed mismatch: STOPPED but LIVE is dangerous, RUNNING but absent needs attention. */
export function procMismatch(cat: StrategyCatalogItem, ses: StrategySessionRow | null): 'danger' | 'warn' | null {
  const proc = ses?.process.proc_state;
  if (!proc) return null;
  if (cat.desired_state === 'STOPPED' && proc === 'LIVE') return 'danger';
  if (cat.desired_state === 'RUNNING' && (proc === 'ABSENT' || proc === 'EXITED')) return 'warn';
  return null;
}

export function joinStrategyRows(
  catalog: StrategyCatalogData | undefined,
  sessions: StrategySessionsData | undefined,
  ops: OperationsData | undefined,
): StrategyRow[] {
  const sesById = new Map((sessions?.items ?? []).map((s) => [s.strategy_id, s]));
  const opById = new Map<string, LongOperationRow>();
  for (const o of ops?.items ?? []) {
    if (o.strategy_id !== null && !opById.has(o.strategy_id)) opById.set(o.strategy_id, o);
  }
  return (catalog?.items ?? []).map((cat) => ({
    strategy_id: cat.strategy_id,
    cat,
    ses: sesById.get(cat.strategy_id) ?? null,
    op: opById.get(cat.strategy_id) ?? null,
  }));
}

function ProcCell({ row }: { row: StrategyRow }) {
  const { cat, ses } = row;
  if (!ses) return <StatusPill kind="UNOBSERVED" text="无会话行" />;
  const text = ses.host_state ? `${ses.process.proc_state} · ${ses.host_state}` : ses.process.proc_state;
  const mm = procMismatch(cat, ses);
  if (mm === 'danger') return <StatusPill kind="DANGER" text={`${text} · 期望 STOPPED`} />;
  if (mm === 'warn') return <StatusPill kind="WARN" text={`${text} · 期望 RUNNING`} />;
  return <StatusDot tone={ses.process.proc_state === 'LIVE' ? 'ok' : 'muted'} text={text} />;
}

const COLUMNS: ColumnDef<StrategyRow, unknown>[] = [
  {
    id: 'strategy_id',
    header: '策略',
    accessorFn: (r) => r.strategy_id,
    cell: (c) => (
      <Link to={strategyHref(c.row.original.strategy_id)} className="font-mono font-semibold text-[var(--fg)]">
        {c.row.original.strategy_id}
      </Link>
    ),
  },
  {
    id: 'desired',
    header: '期望 @ desired_ver',
    accessorFn: (r) => r.cat.desired_state ?? '',
    cell: (c) => {
      const cat = c.row.original.cat;
      return (
        <span className="font-mono text-xs" data-intent={cat.desired_state}>
          {cat.desired_state ?? '—'} @ <Num value={cat.desired_ver} />
        </span>
      );
    },
  },
  { id: 'proc', header: '进程', enableSorting: false, cell: (c) => <ProcCell row={c.row.original} /> },
  {
    id: 'cleared',
    header: '旧单',
    enableSorting: false,
    cell: (c) =>
      c.row.original.cat.cleared === false ? <StatusPill kind="STALE" text="未清" /> : <span className="text-xs">已清</span>,
  },
  {
    id: 'active_generation',
    header: '激活代次',
    accessorFn: (r) => r.cat.active_generation,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.cat.active_generation} />,
  },
  {
    id: 'latest_generation',
    header: '最新代次',
    accessorFn: (r) => r.cat.latest_generation ?? null,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.cat.latest_generation} />,
  },
  {
    id: 'targets',
    header: '当前目标',
    enableSorting: false,
    cell: (c) => {
      const t = c.row.original.ses?.current_targets ?? [];
      if (t.length === 0) return <span className="text-xs text-[var(--fg-3)]">无</span>;
      const blocked = t.filter((x) => x.blocked.length > 0);
      return blocked.length > 0 ? (
        <StatusPill kind="WARN" text={`${t.length} 个 · 阻塞 ${blocked.length}`} />
      ) : (
        <span className="text-xs">{t.length} 个</span>
      );
    },
  },
  {
    id: 'op',
    header: '长动作',
    enableSorting: false,
    cell: (c) => {
      const op = c.row.original.op;
      return op ? (
        <span className="inline-flex items-center gap-1 font-mono text-xs">
          <UiIcon icon={ListTodo} size={14} />
          {op.action} · {op.phase}
        </span>
      ) : (
        <span className="text-xs text-[var(--fg-3)]">—</span>
      );
    },
  },
  {
    id: 'hb',
    header: '最近心跳',
    accessorFn: (r) => r.ses?.last_hb_us ?? null,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.ses?.last_hb_us)}</span>,
  },
  {
    id: 'act',
    header: '操作',
    enableSorting: false,
    cell: (c) => (
      <span className="inline-flex flex-wrap gap-3">
        <Link to={strategyHref(c.row.original.strategy_id)} className="qp-section-link">
          <span>详情</span>
          <UiIcon icon={ChevronRight} size={14} />
        </Link>
        <Link to={strategyDeployHref(c.row.original.strategy_id)} className="qp-section-link">
          <span>登记新代次</span>
        </Link>
      </span>
    ),
  },
];

const rowId = (r: StrategyRow) => r.strategy_id;

function StrategiesBody() {
  const catalog = useView<StrategyCatalogData>('strategy_catalog');
  const sessions = useView<StrategySessionsData>('strategy_sessions');
  const ops = useView<OperationsData>('operations?active_only=true');
  const ri = useView<RuntimeInfoData>('runtime_info');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const baselines = useView<BaselinesData>('baselines');

  const rows = useMemo(() => joinStrategyRows(catalog.data, sessions.data, ops.data), [catalog.data, sessions.data, ops.data]);
  const frame = useViewFrame(catalog, { isEmpty: catalog.meta !== null && rows.length === 0 });
  const anomalies = (baselines.data?.open_anomalies ?? []).filter((a) => !a.resolved);
  const live = rows.filter((r) => r.ses?.process.proc_state === 'LIVE').length;
  const mismatched = rows.filter((r) => procMismatch(r.cat, r.ses) !== null).length;

  return (
    <>
      <SectionBoundary label="上次运行清单">
        <LastRunPanel catalog={catalog} sessions={sessions} ri={ri} rq={rq} ops={ops} />
      </SectionBoundary>

      <ViewFrame
        {...frame}
        title={
          <>
            <UiIcon icon={Workflow} size={16} />
            <span>策略（期望 / 进程 / 旧单 三态分列）</span>
            <span className="qp-section-count">
              {live}/{rows.length} LIVE{mismatched > 0 ? ` · 期望与进程不一致 ${mismatched}` : ''}
            </span>
          </>
        }
        emptyText="策略目录为空：尚未登记任何策略。"
      >
        {anomalies.length > 0 ? (
          <p className="m-0 inline-flex items-center gap-2 text-xs text-[var(--fg-2)]" data-testid="anomaly-note">
            <UiIcon icon={TriangleAlert} size={14} />
            <span>
              账户级未决对账异常 {anomalies.length} 项（{[...new Set(anomalies.map((a) => a.account_id))].join(', ')}）：相关账户交易门可能阻挡策略下单。
            </span>
            <Link to="/accounts" className="qp-section-link">
              查看账户
            </Link>
          </p>
        ) : null}
        <DataTable data={rows} columns={COLUMNS} getRowId={rowId} label="策略列表" stale={frame.state !== 'ready'} />
      </ViewFrame>
    </>
  );
}

export function StrategiesPage() {
  return (
    <section aria-label="策略列表" className="flex flex-col gap-5">
      <PageMasthead
        eyebrow="策略与代次"
        title="策略列表"
        sub="策略目录、进程会话与长动作合并视图；上次运行清单可串行恢复。"
        actions={
          <Link to={STRATEGY_NEW_HREF} className="qp-btn" data-variant="primary">
            <UiIcon icon={Plus} size={16} />
            <span>新建策略</span>
          </Link>
        }
      />
      <SectionBoundary label="策略列表">
        <StrategiesBody />
      </SectionBoundary>
    </section>
  );
}
