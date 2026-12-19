import type { ColumnDef } from '@tanstack/react-table';
import { ChevronRight, ListTree, RefreshCw } from 'lucide-react';
import { useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router';

import { CursorPager } from '@/components/domain/CursorPager';
import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { AccountIntents } from '@/components/domain/OpenIntentsPanel';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusPill } from '@/components/domain/StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Button } from '@/components/ui/Button';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/ToggleGroup';
import { UiIcon } from '@/components/ui/UiIcon';
import { HEAD_CURSOR, useCursorPages } from '@/hooks/useCursorPages';
import { useEngine, useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { accountHref } from '@/lib/domain';
import { cmpDec, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type {
  AccountGatesData,
  ActivityData,
  ActivityRow,
  QueueDepthRow,
  RiskAndQueuesData,
} from '@/types/wire';

export const MAX_ACCOUNTS = 16;

export const QUEUE_COLUMNS: ColumnDef<QueueDepthRow, string>[] = [
  {
    accessorKey: 'account_id',
    header: '账户',
    cell: (c) => (
      <Link to={accountHref(c.row.original.account_id)} className="qp-inline-link">
        {c.row.original.account_id}
      </Link>
    ),
  },
  ...(['p0', 'p1', 'p2', 'p3'] as const).map(
    (k): ColumnDef<QueueDepthRow, string> => ({
      accessorKey: k,
      header: k.toUpperCase(),
      sortingFn: decSortingFn,
      meta: { numeric: true },
      cell: (c) => <Num value={c.row.original[k]} />,
    }),
  ),
  {
    accessorKey: 'tokens_e4',
    header: '撤单令牌',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num kind="e4" value={c.row.original.tokens_e4} />,
  },
];

function QueuesSection() {
  const slot = useView<RiskAndQueuesData>('risk_and_queues');
  const queues = slot.data?.queues ?? [];
  const frame = useViewFrame(slot, { isEmpty: queues.length === 0 });
  const overflow = slot.data?.fee_overflow_accounts ?? [];
  const active = (slot.data?.pauses ?? []).filter((p) => p.state === 'ACTIVE').length;
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="queues"
      title={
        <>
          <UiIcon icon={ListTree} size={16} />
          <span>P0–P3 撤单队列与令牌桶</span>
        </>
      }
      actions={
        <Link to="/control" className="qp-section-link">
          <span>生效暂停 {active}</span>
          <UiIcon icon={ChevronRight} size={14} />
        </Link>
      }
      emptyText="当前没有撤单队列"
    >
      <DataTable data={queues} columns={QUEUE_COLUMNS} getRowId={(r) => r.account_id} label="撤单队列" stale={frameIsStale(frame.state)} />
      {overflow.length > 0 ? (
        <p className="qp-note-line">
          <StatusPill kind="MANUAL_HOLD" text={`费用溢出：${overflow.join(', ')}`} />
        </p>
      ) : null}
    </ViewFrame>
  );
}

const ACTIVITY_TABS = [
  { kind: 'orders', label: '历史委托' },
  { kind: 'trades', label: '历史成交' },
  { kind: 'targets', label: '历史目标' },
] as const;

type ActivityKind = (typeof ACTIVITY_TABS)[number]['kind'];

const ACTIVITY_COLUMNS: ColumnDef<ActivityRow, string | null>[] = [
  {
    accessorKey: 'ts_us',
    header: '时间',
    enableSorting: false,
    cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.ts_us)}</span>,
  },
  { accessorKey: 'account_id', header: '账户', enableSorting: false, cell: (c) => c.row.original.account_id ?? '—' },
  {
    id: 'owner',
    header: '归属',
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
  { accessorKey: 'symbol', header: '标的', enableSorting: false, cell: (c) => c.row.original.symbol ?? '—' },
  { accessorKey: 'summary', header: '摘要', enableSorting: false },
  { accessorKey: 'record_id', header: '记录', enableSorting: false, cell: (c) => <code>{c.row.original.record_id}</code> },
];

/**
 * Closed history is a cursor-paged, point-in-time snapshot (never subscribed); refresh is explicit. The refresh button
 * is portalled into the tab strip so it does not take a row of its own above the table.
 */
function ActivityHistory({ kind, actionSlot }: { kind: ActivityKind; actionSlot: HTMLElement | null }) {
  const pages = useCursorPages();
  const engine = useEngine();
  const key = viewKey('activity', { kind, before: pages.before ?? HEAD_CURSOR });
  const slot = useView<ActivityData>(key);
  const items = slot.data?.items ?? [];
  const frame = useViewFrame(slot, { isEmpty: items.length === 0 });
  const next = slot.data?.next_before ?? null;
  const refresh = (
    <Button size="sm" onClick={() => engine.refetch([key])}>
      <UiIcon icon={RefreshCw} size={14} />
      <span>刷新快照</span>
    </Button>
  );
  return (
    <ViewFrame
      {...frame}
      testId={`activity-${kind}`}
      emptyText={pages.depth === 0 ? '当前没有历史记录' : '更早没有记录'}
      actions={actionSlot ? undefined : refresh}
    >
      {actionSlot ? createPortal(refresh, actionSlot) : null}
      <DataTable
        data={items}
        columns={ACTIVITY_COLUMNS}
        getRowId={(r) => `${r.kind}:${r.record_id}`}
        label="历史记录"
        stale={frameIsStale(frame.state)}
      />
      <CursorPager
        onBefore={next !== null ? () => pages.older(next) : null}
        onAfter={pages.depth > 0 ? pages.newer : null}
        sampleUs={slot.meta?.as_of_us ?? null}
        busy={slot.status === 'loading'}
      />
    </ViewFrame>
  );
}

export function OrdersPage() {
  const gates = useView<AccountGatesData>('account_gates');
  const accounts = useMemo(
    () =>
      (gates.data?.items ?? [])
        .slice()
        .sort((a, b) => cmpDec(b.unknown_cnt, a.unknown_cnt) || a.account_id.localeCompare(b.account_id)),
    [gates.data],
  );
  const [chosen, setChosen] = useState<readonly string[] | null>(null);
  const [tab, setTab] = useState<ActivityKind>('orders');
  const [historySlot, setHistorySlot] = useState<HTMLElement | null>(null);
  const shown = (chosen ?? accounts.slice(0, MAX_ACCOUNTS).map((a) => a.account_id)).slice(0, MAX_ACCOUNTS);
  const hidden = accounts.length - shown.length;

  return (
    <section aria-label="订单与队列" className="qp-page">
      <PageMasthead
        title="订单与队列"
      />

      <div className="qp-filter-bar" data-testid="account-filter">
        <span className="qp-filter-label">展开账户</span>
        <ToggleGroup type="multiple" value={[...shown]} onValueChange={(v) => setChosen(v)} aria-label="选择展开的账户">
          {accounts.map((a) => (
            <ToggleGroupItem key={a.account_id} value={a.account_id}>
              {a.account_id}
              {cmpDec(a.unknown_cnt, '0') > 0 ? ` · UNK ${a.unknown_cnt}` : ''}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {hidden > 0 ? <StatusPill kind="STALE" text={`部分覆盖：${hidden} 个账户未展开`} /> : null}
      </div>

      <div className="qp-stack">
        {shown.map((id) => (
          <AccountIntents key={id} accountId={id} />
        ))}
        <QueuesSection />
        <section className="qp-panel-quiet" aria-label="历史记录">
          <div className="qp-section-head">
            <h2 className="qp-section-title">
              <span>历史记录</span>
              <span className="qp-section-count">时点快照 · 不随事件刷新</span>
            </h2>
          </div>
          <Tabs value={tab} onValueChange={(v) => setTab(v as ActivityKind)}>
            <div className="qp-tabs-bar">
              <TabsList aria-label="历史类型">
                {ACTIVITY_TABS.map((t) => (
                  <TabsTrigger key={t.kind} value={t.kind}>
                    {t.label}
                  </TabsTrigger>
                ))}
              </TabsList>
              <span ref={setHistorySlot} className="inline-flex" data-testid="activity-actions" />
            </div>
            <TabsContent value={tab}>
              <ActivityHistory key={tab} kind={tab} actionSlot={historySlot} />
            </TabsContent>
          </Tabs>
        </section>
      </div>
    </section>
  );
}
