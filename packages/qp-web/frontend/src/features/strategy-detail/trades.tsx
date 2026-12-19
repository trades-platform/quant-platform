import type { ColumnDef } from '@tanstack/react-table';
import { RefreshCw } from 'lucide-react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { DirectionMark } from '@/components/domain/DirectionMark';
import { Num } from '@/components/domain/Num';
import { StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine } from '@/hooks/useRealtime';
import { statusText } from '@/lib/domain';
import { cmpDec } from '@/lib/num';
import type { ViewSlot } from '@/lib/realtime';
import { fmtTsUs } from '@/lib/time';
import type { ActivityData, ActivityRow } from '@/types/wire';

/** One order or trade record, with the side/qty/price/state qp-exec packs into `summary` when it can be read. */
export interface TradeRecord {
  readonly row: ActivityRow;
  readonly side: string | null;
  readonly qty: string | null;
  readonly priceE4: string | null;
  readonly state: string | null;
}

// qp-exec summaries: orders `<biz> <qty>@<price_e4> <dispatch_state>`, trades `<side> <qty>@<price_e4>`.
const SUMMARY_RE = /^([A-Z_]+) (-?[0-9]+)@([0-9]+)(?: ([A-Z_]+))?$/;

export function tradeRecord(row: ActivityRow): TradeRecord {
  const m = SUMMARY_RE.exec(row.summary);
  if (!m) return { row, side: null, qty: null, priceE4: null, state: null };
  return { row, side: m[1] ?? null, qty: m[2] ?? null, priceE4: m[3] === '0' ? null : (m[3] ?? null), state: m[4] ?? null };
}

function SideCell({ side }: { side: string | null }) {
  if (side === 'BUY' || side === 'SELL') return <DirectionMark side={side} />;
  return side ? <code>{side}</code> : <span className="qp-kv-null">—</span>;
}

const recordId = (r: TradeRecord) => `${r.row.kind}:${r.row.record_id}`;

function columns(withKind: boolean, withAccount: boolean): ColumnDef<TradeRecord, unknown>[] {
  const cols: ColumnDef<TradeRecord, unknown>[] = [
    { id: 'ts', header: '时间', enableSorting: false, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.row.ts_us)}</span> },
  ];
  if (withKind) cols.push({ id: 'kind', header: '类型', enableSorting: false, cell: (c) => (c.row.original.row.kind === 'trades' ? '成交' : '委托') });
  cols.push(
    { id: 'symbol', header: '标的', enableSorting: false, cell: (c) => <code>{c.row.original.row.symbol ?? '—'}</code> },
    { id: 'side', header: '方向', enableSorting: false, cell: (c) => <SideCell side={c.row.original.side} /> },
    { id: 'qty', header: '数量', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.qty} /> },
    { id: 'px', header: '价格', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="price" value={c.row.original.priceE4} /> },
    {
      id: 'state',
      header: '状态',
      enableSorting: false,
      cell: (c) => {
        const r = c.row.original;
        if (r.side === null) return <span className="text-xs">{r.row.summary}</span>;
        if (r.row.kind === 'trades') return '已成交';
        return r.state ? <span className="font-mono text-xs">{statusText(r.state)}</span> : '—';
      },
    },
  );
  if (withAccount) cols.push({ id: 'acct', header: '账户', enableSorting: false, cell: (c) => <code>{c.row.original.row.account_id ?? '—'}</code> });
  return cols;
}

const FULL_COLUMNS = columns(false, true);
const RECENT_COLUMNS = columns(true, false);

/** Newest first across orders and trades, `limit` rows. */
export function recentRecords(orders: readonly ActivityRow[], trades: readonly ActivityRow[], limit: number): TradeRecord[] {
  return [...orders, ...trades]
    .sort((a, b) => cmpDec(b.ts_us, a.ts_us))
    .slice(0, limit)
    .map(tradeRecord);
}

export function RecentTradesTable({ records, label, emptyText }: { records: readonly TradeRecord[]; label: string; emptyText: string }) {
  return <DataTable data={[...records]} columns={RECENT_COLUMNS} getRowId={recordId} label={label} emptyText={emptyText} />;
}

/** One strategy-scoped activity list (orders or trades): newest page, honest loading / stale / empty states. */
export function ActivityList({
  title,
  slot,
  rows,
  viewKeyName,
  testId,
}: {
  title: string;
  slot: ViewSlot<ActivityData>;
  rows: readonly ActivityRow[];
  viewKeyName: string;
  testId: string;
}) {
  const engine = useEngine();
  const stale = slot.stale && slot.meta !== null;
  return (
    <div className="flex flex-col gap-1" data-testid={testId} data-view-key={viewKeyName} data-state={slot.status}>
      <div className="flex flex-wrap items-center gap-3">
        <h4 className="m-0 text-xs font-semibold text-[var(--fg-2)]">
          {title} <span className="qp-section-count">{rows.length}</span>
        </h4>
        {stale ? <StatusPill kind="STALE" /> : null}
        {slot.data?.next_before ? <span className="text-xs text-[var(--fg-3)]">仅最近一页</span> : null}
        <Button size="sm" variant="ghost" className="ml-auto" onClick={() => engine.refetch([viewKeyName])}>
          <UiIcon icon={RefreshCw} size={14} />
          <span>刷新</span>
        </Button>
      </div>
      <DataTable
        data={rows.map(tradeRecord)}
        columns={FULL_COLUMNS}
        getRowId={recordId}
        label={`本策略${title}`}
        stale={stale}
        emptyText={slot.status === 'error' ? `读取失败（${slot.errorCode ?? '未知'}）` : slot.meta === null ? '正在读取…' : `本策略暂无${title}记录`}
      />
    </div>
  );
}

export function AllOrdersLink() {
  return (
    <Link to="/orders" className="qp-section-link">
      委托与队列 →
    </Link>
  );
}
