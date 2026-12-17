import type { ColumnDef } from '@tanstack/react-table';
import { ListOrdered } from 'lucide-react';
import { useMemo } from 'react';
import { Link } from 'react-router';

import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { accountHref } from '@/lib/domain';
import { columnFracDigits, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { OpenIntentRow, OpenIntentsData } from '@/types/wire';

import { ColumnFracProvider, useColumnFrac } from './ColumnFrac';
import { DataTable } from './DataTable';
import { DirectionMark } from './DirectionMark';
import { Num } from './Num';
import { StatusDot, StatusPill } from './StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from './ViewFrame';

function PriceCell({ v }: { v: string | null }) {
  return <Num kind="price" value={v} frac={useColumnFrac('price_e4') ?? 2} />;
}

function DispatchCell({ state }: { state: string }) {
  if (state === 'UNKNOWN') return <StatusPill kind="UNKNOWN" text="UNKNOWN" />;
  if (state === 'ACKED') return <StatusDot tone="ok" text="ACKED" />;
  return <span className="qp-code-text">{state}</span>;
}

function CancelCell({ state }: { state: string }) {
  if (state === 'NONE') return <span className="qp-muted">—</span>;
  if (state === 'FAILED') return <StatusPill kind="DANGER" text="FAILED" />;
  return <StatusPill kind="WARN" text={state} />;
}

export function SideCell({ side }: { side: string }) {
  return side === 'BUY' || side === 'SELL' ? <DirectionMark side={side} /> : <span className="qp-muted">{side}</span>;
}

export const INTENT_COLUMNS: ColumnDef<OpenIntentRow, string | null>[] = [
  { accessorKey: 'cid', header: 'cid', enableSorting: false, cell: (c) => <code>{c.row.original.cid}</code> },
  { accessorKey: 'symbol', header: '标的', cell: (c) => c.row.original.symbol ?? '—' },
  { accessorKey: 'side', header: '方向', enableSorting: false, cell: (c) => <SideCell side={c.row.original.side} /> },
  { accessorKey: 'biz', header: '业务', cell: (c) => <span className="qp-code-text">{c.row.original.biz}</span> },
  {
    accessorKey: 'qty',
    header: '数量',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.qty} />,
  },
  {
    accessorKey: 'filled_qty',
    header: '已成',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.filled_qty} />,
  },
  {
    accessorKey: 'price_e4',
    header: '价格',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <PriceCell v={c.row.original.price_e4} />,
  },
  { accessorKey: 'dispatch_state', header: '派发', cell: (c) => <DispatchCell state={c.row.original.dispatch_state} /> },
  {
    accessorKey: 'gateway_state',
    header: '柜台',
    cell: (c) => <span className="qp-code-text">{c.row.original.gateway_state ?? '—'}</span>,
  },
  { accessorKey: 'cancel_state', header: '撤单', cell: (c) => <CancelCell state={c.row.original.cancel_state} /> },
  {
    id: 'owner',
    header: '归属（策略/book/代次/目标）',
    enableSorting: false,
    cell: (c) => {
      const r = c.row.original;
      return (
        <code className="qp-owner">
          {r.strategy_id}/{r.book}/#{r.generation}/{r.target_id}
        </code>
      );
    },
  },
  {
    accessorKey: 'created_us',
    header: '创建',
    sortingFn: decSortingFn,
    cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.created_us)}</span>,
  },
];

const intentRowId = (r: OpenIntentRow) => `${r.account_id}:${r.cid}`;

/** One account's open intents (open_intents is per-account by contract). */
export function AccountIntents({ accountId, title = '活动单' }: { accountId: string; title?: string }) {
  const slot = useView<OpenIntentsData>(viewKey('open_intents', { account_id: accountId }));
  const items = useMemo(() => slot.data?.items ?? [], [slot.data]);
  const frame = useViewFrame(slot, { isEmpty: items.length === 0 });
  const frac = useMemo(() => ({ price_e4: columnFracDigits(items.map((r) => r.price_e4), 4, 2) }), [items]);
  const unknown = items.filter((r) => r.dispatch_state === 'UNKNOWN').length;
  const truncated = slot.data ? (slot.data.truncated ?? null) : undefined;
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId={`intents-${accountId}`}
      title={
        <>
          <UiIcon icon={ListOrdered} size={16} />
          <span>{title} · </span>
          <Link to={accountHref(accountId)} className="qp-inline-link">
            {accountId}
          </Link>
          <span className="qp-section-count">{items.length}</span>
          {unknown > 0 ? <StatusPill kind="UNKNOWN" text={`UNKNOWN ${unknown}`} /> : null}
          {truncated === true ? (
            <StatusPill kind="STALE" text={`已截断 · 共 ${slot.data?.total ?? '—'} 笔`} />
          ) : truncated === null ? (
            <StatusPill kind="UNOBSERVED" text="完整性未知" />
          ) : null}
        </>
      }
      emptyText={`账户 ${accountId} 当前没有活动单`}
    >
      <ColumnFracProvider value={frac}>
        <DataTable
          data={items}
          columns={INTENT_COLUMNS}
          getRowId={intentRowId}
          label={`账户 ${accountId} 活动单`}
          stale={frameIsStale(frame.state)}
        />
      </ColumnFracProvider>
    </ViewFrame>
  );
}
