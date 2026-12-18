// data_maint long operations as qp-exec tracks them (`operations` view), joined with qp-data's own brief of each
// operation (summary `maint_recent`) and, on demand, its per-day result (GET /api/data/inspect/maint/<op_id>).

import type { ColumnDef } from '@tanstack/react-table';
import { History, ListChecks, RefreshCw, TriangleAlert } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { DataRestartAction } from '@/components/domain/OpsWrites';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { getDataMaintResult, type DataMaintBrief, type DataMaintDay, type DataMaintResult } from '@/lib/api';
import { cmpDec } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { LongOperationRow, OperationsData } from '@/types/wire';

import { OP_LABEL } from './DataMaintPanel';
import { dataMaintOps, type DataSummaryState } from './useDataSummary';

interface MaintRow {
  readonly op: LongOperationRow;
  readonly brief: DataMaintBrief | null;
}

function OpState({ op }: { op: LongOperationRow }) {
  if (op.state === 'SUCCEEDED') return <StatusDot tone="ok" text="SUCCEEDED" />;
  if (op.state === 'FAILED' || op.state === 'TIMED_OUT' || op.state === 'INTERRUPTED') {
    return <StatusPill kind="DANGER" text={`${op.state}${op.reason ? ` · ${op.reason}` : ''}`} />;
  }
  return <StatusPill kind="WARN" text={`${op.state} · ${op.phase}`} />;
}

const OUTCOME_LABEL: Readonly<Record<string, string>> = {
  MATCH: '一致',
  CONFLICT: '冲突',
  UNCACHED: '未缓存',
  LOADED: '已载入',
  ALREADY: '已在缓存',
  NOT_CACHED_GUARD: '守卫未过，未缓存',
  UNAVAILABLE: '不可得',
};

function Outcome({ day }: { day: DataMaintDay }) {
  const text = `${day.outcome} ${OUTCOME_LABEL[day.outcome] ?? ''}`.trim();
  if (day.outcome === 'CONFLICT') return <StatusPill kind="DANGER" text={text} />;
  if (day.outcome === 'UNAVAILABLE' || day.outcome === 'NOT_CACHED_GUARD') return <StatusPill kind="WARN" text={text} />;
  return <StatusDot tone={day.outcome === 'UNCACHED' ? 'muted' : 'ok'} text={text} />;
}

const DAY_COLUMNS: ColumnDef<DataMaintDay, unknown>[] = [
  { accessorKey: 'day', header: '日期', cell: (c) => <code>{c.row.original.day}</code> },
  { accessorKey: 'outcome', header: '结论', cell: (c) => <Outcome day={c.row.original} /> },
  { accessorKey: 'code', header: '错误码', cell: (c) => c.row.original.code ?? '—' },
  { accessorKey: 'rows', header: '行数', sortingFn: (a, b) => cmpDec(a.original.rows ?? '0', b.original.rows ?? '0'), meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
  { accessorKey: 'cached_digest', header: '缓存摘要', enableSorting: false, cell: (c) => <code>{c.row.original.cached_digest ?? '—'}</code> },
  { accessorKey: 'upstream_digest', header: '上游摘要', enableSorting: false, cell: (c) => <code>{c.row.original.upstream_digest ?? '—'}</code> },
];

const COUNT_KEYS = ['match', 'conflict', 'uncached', 'loaded', 'already', 'not_cached_guard', 'unavailable'] as const;

type DetailPhase =
  | { readonly kind: 'loading' }
  | { readonly kind: 'ok'; readonly result: DataMaintResult; readonly asOfUs: string }
  | { readonly kind: 'error'; readonly code: string; readonly notFound: boolean };

/** The per-day result of one operation, read once when opened (and on 「重新读取」). */
function MaintDetail({ opId }: { opId: string }) {
  const [nonce, setNonce] = useState(0);
  const [phase, setPhase] = useState<{ readonly key: number; readonly value: DetailPhase } | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    void getDataMaintResult(opId, ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      setPhase({
        key: nonce,
        value:
          r.kind === 'ok'
            ? { kind: 'ok', result: r.env.body, asOfUs: r.env.as_of_us }
            : r.kind === 'network'
              ? { kind: 'error', code: 'E_NETWORK', notFound: false }
              : { kind: 'error', code: r.code ?? `HTTP ${r.status}`, notFound: r.status === 404 },
      });
    });
    return () => ctl.abort();
  }, [opId, nonce]);
  const p: DetailPhase = phase === null || phase.key !== nonce ? { kind: 'loading' } : phase.value;
  return (
    <section className="qp-panel-quiet qp-subsection" aria-label={`维护明细 ${opId}`} data-testid="data-maint-detail" data-phase={p.kind}>
      <div className="qp-section-head">
        <h3 className="qp-section-title">
          <UiIcon icon={ListChecks} size={16} />
          <span>逐日明细</span>
          <code className="qp-section-count">{opId}</code>
          {p.kind === 'ok' ? <span className="qp-section-count">时点快照 · {fmtTsUs(p.asOfUs)}</span> : null}
        </h3>
        <Button size="sm" onClick={() => setNonce((n) => n + 1)} disabled={p.kind === 'loading'}>
          <UiIcon icon={RefreshCw} size={14} />
          <span>重新读取</span>
        </Button>
      </div>
      {p.kind === 'loading' ? <p className="qp-module-quiet">读取中…</p> : null}
      {p.kind === 'error' ? (
        <p className="qp-module-quiet" role="alert" data-testid="data-maint-detail-error">
          {p.notFound
            ? 'qp-data 未保留该操作的明细（qp-data 已重启，或已被更新的操作挤出最近 32 条结果）。'
            : `明细读取失败（${p.code}）。`}
        </p>
      ) : null}
      {p.kind === 'ok' ? <DetailBody result={p.result} /> : null}
    </section>
  );
}

function DetailBody({ result }: { result: DataMaintResult }) {
  const conflicts = cmpDec(result.counts['conflict'] ?? '0', '0') > 0;
  return (
    <>
      <p className="m-0 text-[13px]" data-testid="data-maint-detail-head">
        {result.op} · {result.source_id} · {result.symbol} {result.period} {result.adjust_mode} · {result.start_day} – {result.end_day}
        {result.anchor_day ? ` · anchor_day ${result.anchor_day}` : ''} · {result.state}
        {result.code ? ` · ${result.code}` : ''}
        {result.summary ? ` · ${result.summary}` : ''}
      </p>
      <p className="m-0 flex flex-wrap gap-x-4 font-mono text-xs" data-testid="data-maint-counts">
        {COUNT_KEYS.filter((k) => cmpDec(result.counts[k] ?? '0', '0') > 0).map((k) => (
          <span key={k}>
            {k.toUpperCase()} {result.counts[k]}
          </span>
        ))}
      </p>
      {conflicts ? (
        <div className="flex flex-col gap-2" role="alert" data-testid="data-maint-conflict">
          <p className="m-0 flex items-center gap-2 text-[13px] text-[var(--danger)]">
            <UiIcon icon={TriangleAlert} size={14} />
            <span>
              发现 {result.counts['conflict']} 个冲突日（上游已回溯修订）。缓存未被改写；采纳修订的唯一方式是重启 qp-data（全体策略收到
              feed_changed 与 GAP）。
            </span>
          </p>
          <DataRestartAction testId="write-data-restart-maint" />
        </div>
      ) : null}
      <DataTable data={result.days} columns={DAY_COLUMNS} getRowId={(d) => d.day} label="逐日结论" emptyText="没有逐日结论（操作未执行到任何一日）" />
    </>
  );
}

/**
 * Maintenance log. With `sourceId` only operations qp-data attributes to that source are listed (an operation whose
 * brief qp-data no longer keeps cannot be attributed and is only listed on /modules/data).
 */
export function DataMaintLog({ summary, sourceId, testId }: { summary: DataSummaryState; sourceId?: string; testId: string }) {
  const slot = useView<OperationsData>('operations');
  const [open, setOpen] = useState<string | null>(null);
  const briefs = useMemo(() => new Map((summary.body?.maint_recent ?? []).map((b) => [b.op_id, b])), [summary.body]);
  const all = useMemo<MaintRow[]>(() => dataMaintOps(slot.data?.items).map((op) => ({ op, brief: briefs.get(op.operation_id) ?? null })), [slot.data, briefs]);
  const rows = sourceId === undefined ? all : all.filter((r) => r.brief?.source_id === sourceId);
  const unattributed = sourceId === undefined ? 0 : all.filter((r) => r.brief === null).length;
  const frame = useViewFrame(slot, { isEmpty: rows.length === 0 });
  const columns = useMemo<ColumnDef<MaintRow, unknown>[]>(
    () => [
      { id: 'op', header: '操作', cell: (c) => (c.row.original.brief ? `${c.row.original.brief.op} ${OP_LABEL[c.row.original.brief.op]}` : '—') },
      {
        id: 'series',
        header: '序列',
        cell: (c) => {
          const b = c.row.original.brief;
          return b ? <code>{`${b.source_id} · ${b.symbol} ${b.period} ${b.adjust_mode}`}</code> : <span className="qp-muted">—</span>;
        },
      },
      { id: 'range', header: '范围', cell: (c) => (c.row.original.brief ? `${c.row.original.brief.start_day} – ${c.row.original.brief.end_day}` : '—') },
      { id: 'state', header: '状态', cell: (c) => <OpState op={c.row.original.op} /> },
      { id: 'summary', header: '摘要', cell: (c) => <code>{c.row.original.brief?.summary ?? (c.row.original.op.state === 'SUCCEEDED' ? c.row.original.op.reason : null) ?? '—'}</code> },
      { id: 'updated', header: '更新', enableSorting: false, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.op.updated_us)}</span> },
      {
        id: 'detail',
        header: '明细',
        enableSorting: false,
        cell: (c) => {
          const id = c.row.original.op.operation_id;
          return (
            <Button size="sm" aria-expanded={open === id} onClick={() => setOpen((cur) => (cur === id ? null : id))} data-testid={`maint-detail-${id}`}>
              {open === id ? '收起' : '逐日明细'}
            </Button>
          );
        },
      },
    ],
    [open],
  );
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId={testId}
      title={
        <>
          <UiIcon icon={History} size={16} />
          <span>维护记录</span>
          <span className="qp-section-count">{rows.filter((r) => r.op.state === 'ACCEPTED' || r.op.state === 'RUNNING').length} 进行中</span>
          {summary.phase === 'error' ? <StatusPill kind="STALE" text={`qp-data 摘要不可用（${summary.errorCode ?? '未知'}）：操作参数未展开`} /> : null}
        </>
      }
      emptyText={sourceId === undefined ? '尚无维护操作（qp-exec 长动作记录）' : '尚无归属到该行情源的维护操作'}
    >
      <DataTable data={rows} columns={columns} getRowId={(r) => r.op.operation_id} label="维护记录" stale={frameIsStale(frame.state)} />
      {unattributed > 0 ? (
        <p className="qp-module-quiet" data-testid={`${testId}-unattributed`}>
          另有 {unattributed} 条维护操作无法归属到行情源（qp-data 已不再保留其摘要），见 qp-data 内部页。
        </p>
      ) : null}
      {open !== null && rows.some((r) => r.op.operation_id === open) ? <MaintDetail key={open} opId={open} /> : null}
    </ViewFrame>
  );
}
