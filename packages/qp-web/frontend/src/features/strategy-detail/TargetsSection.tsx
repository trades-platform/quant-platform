import type { ColumnDef } from '@tanstack/react-table';
import { ArrowLeftRight, BookOpen, Crosshair, ListOrdered } from 'lucide-react';
import { useMemo } from 'react';

import { DataTable } from '@/components/domain/DataTable';
import { DirectionMark } from '@/components/domain/DirectionMark';
import { Num } from '@/components/domain/Num';
import { StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { BookCashRow, BookPositionRow, CurrentTargetRef, OpenIntentRow, OpenIntentsData } from '@/types/wire';

import { DetailSection } from './Kv';
import { ActivityList, AllOrdersLink } from './trades';
import type { StrategyDetailData } from './useStrategyDetail';

const num = <T,>(id: string, header: string, get: (r: T) => string | null | undefined, kind: 'int' | 'e4' | 'price' = 'int'): ColumnDef<T, unknown> => ({
  id,
  header,
  accessorFn: (r) => get(r) ?? null,
  sortingFn: decSortingFn,
  meta: { numeric: true },
  cell: (c) => <Num kind={kind} value={get(c.row.original)} />,
});

const TARGET_COLUMNS: ColumnDef<CurrentTargetRef, unknown>[] = [
  { id: 'book', header: 'book', enableSorting: false, cell: (c) => <span className="font-mono">{c.row.original.book}</span> },
  num<CurrentTargetRef>('generation', '代次', (t) => t.generation),
  num<CurrentTargetRef>('target_id', '目标', (t) => t.target_id),
  { id: 'state', header: '状态', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{c.row.original.state}</span> },
  num<CurrentTargetRef>('state_ver', 'state_ver', (t) => t.state_ver),
  {
    id: 'blocked',
    header: '阻塞',
    enableSorting: false,
    cell: (c) =>
      c.row.original.blocked.length > 0 ? <StatusPill kind="WARN" text={c.row.original.blocked.join(', ')} /> : <span className="text-xs">—</span>,
  },
];

const CASH_COLUMNS: ColumnDef<BookCashRow, unknown>[] = [
  { id: 'acct', header: '账户 / book', enableSorting: false, cell: (c) => <span className="font-mono">{c.row.original.account_id} / {c.row.original.book}</span> },
  num<BookCashRow>('budget', '预算上限', (r) => r.budget_cap_e4, 'e4'),
  num<BookCashRow>('settled', '结算现金', (r) => r.settled_cash_e4, 'e4'),
  num<BookCashRow>('reserved', '预占现金', (r) => r.reserved_cash_e4, 'e4'),
  num<BookCashRow>('pending', '待成交现金', (r) => r.pending_fill_cash_e4, 'e4'),
  num<BookCashRow>('fee', '费用估计', (r) => r.fee_est_e4, 'e4'),
  num<BookCashRow>('pnl', '已实现盈亏', (r) => r.realized_pnl_e4, 'e4'),
];

const POS_COLUMNS: ColumnDef<BookPositionRow, unknown>[] = [
  { id: 'acct', header: '账户 / book', enableSorting: false, cell: (c) => <span className="font-mono">{c.row.original.account_id} / {c.row.original.book}</span> },
  { id: 'symbol', header: '标的', accessorFn: (r) => r.symbol, cell: (c) => <span className="font-mono">{c.row.original.symbol}</span> },
  num<BookPositionRow>('total', '总持仓', (r) => r.total_qty),
  num<BookPositionRow>('sellable', '昨仓可卖', (r) => r.yesterday_sellable_qty),
  num<BookPositionRow>('today', '今日买入', (r) => r.today_bought_qty),
  num<BookPositionRow>('reserved', '预占卖出', (r) => r.reserved_sell_qty),
  num<BookPositionRow>('pending', '待成交（带符号）', (r) => r.pending_fill_signed_qty),
  num<BookPositionRow>('cost', '均价', (r) => r.avg_cost_e4, 'price'),
];

const INTENT_COLUMNS: ColumnDef<OpenIntentRow, unknown>[] = [
  { id: 'cid', header: 'cid', enableSorting: false, cell: (c) => <code className="font-mono text-xs">{c.row.original.cid}</code> },
  { id: 'book', header: 'book / 代次 / 目标', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{c.row.original.book} / #{c.row.original.generation} / {c.row.original.target_id}</span> },
  { id: 'symbol', header: '标的', enableSorting: false, cell: (c) => <span className="font-mono">{c.row.original.symbol ?? '—'}</span> },
  {
    id: 'side',
    header: '方向',
    enableSorting: false,
    cell: (c) => {
      const s = c.row.original.side;
      return s === 'BUY' || s === 'SELL' ? <DirectionMark side={s} /> : <span className="text-xs">{s}</span>;
    },
  },
  num<OpenIntentRow>('qty', '数量', (r) => r.qty),
  num<OpenIntentRow>('filled', '已成交', (r) => r.filled_qty),
  num<OpenIntentRow>('price', '价格', (r) => r.price_e4, 'price'),
  { id: 'dispatch', header: '派发 / 柜台', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{c.row.original.dispatch_state} / {c.row.original.gateway_state ?? '—'}</span> },
  { id: 'created', header: '创建', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.created_us)}</span> },
];

const targetId = (t: CurrentTargetRef) => `${t.book}:${t.generation}:${t.target_id}`;
const cashId = (r: BookCashRow) => `${r.account_id}:${r.book}`;
const posId = (r: BookPositionRow) => `${r.account_id}:${r.book}:${r.symbol}`;
const intentId = (r: OpenIntentRow) => `${r.account_id}:${r.cid}`;

function AccountIntents({ accountId, sid }: { accountId: string; sid: string }) {
  const slot = useView<OpenIntentsData>(viewKey('open_intents', { account_id: accountId }));
  const rows = useMemo(() => (slot.data?.items ?? []).filter((r) => r.strategy_id === sid), [slot.data, sid]);
  return (
    <div className="flex flex-col gap-1" data-view-key={slot.key} data-state={slot.status}>
      <h4 className="m-0 text-xs font-semibold text-[var(--fg-2)]">
        账户 <span className="font-mono">{accountId}</span> · 本策略活动单 {rows.length}
        {slot.stale && slot.meta !== null ? ' · 数据过期' : ''}
      </h4>
      <DataTable
        data={rows}
        columns={INTENT_COLUMNS}
        getRowId={intentId}
        label={`账户 ${accountId} 本策略活动单`}
        stale={slot.stale && slot.meta !== null}
        emptyText={slot.meta === null ? '正在读取…' : '该账户下没有本策略的活动单。'}
      />
    </div>
  );
}

export function TargetsSection({ d }: { d: StrategyDetailData }) {
  const targets = d.ses?.current_targets ?? [];
  const ledgerStale = d.ledger.stale && d.ledger.meta !== null;
  return (
    <DetailSection id="targets" title="运行目标、交易与子账本" icon={<UiIcon icon={Crosshair} size={16} />} actions={<AllOrdersLink />}>
      <DataTable
        data={targets}
        columns={TARGET_COLUMNS}
        getRowId={targetId}
        label="当前运行目标"
        stale={d.sessions.stale && d.sessions.meta !== null}
        emptyText="该策略当前没有运行目标。"
      />

      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={ArrowLeftRight} size={16} />
        <span>委托与成交</span>
      </h3>
      <div className="flex flex-col gap-4" data-testid="strategy-trades">
        <ActivityList title="委托" slot={d.orders} rows={d.orderRows} viewKeyName={d.keys.orders} testId="strategy-orders" />
        <ActivityList title="成交" slot={d.trades} rows={d.tradeRows} viewKeyName={d.keys.trades} testId="strategy-fills" />
      </div>

      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={BookOpen} size={16} />
        <span>子账本现金与预占（E4 精确）</span>
      </h3>
      <DataTable
        data={d.ledger.data?.cash_rows ?? []}
        columns={CASH_COLUMNS}
        getRowId={cashId}
        label="子账本现金"
        stale={ledgerStale}
        emptyText={d.ledger.meta === null ? '正在读取 ledger_detail…' : '该策略没有子账本现金行。'}
      />
      <DataTable
        data={d.ledger.data?.position_rows ?? []}
        columns={POS_COLUMNS}
        getRowId={posId}
        label="子账本持仓"
        stale={ledgerStale}
        emptyText={d.ledger.meta === null ? '正在读取 ledger_detail…' : '该策略没有持仓。'}
      />

      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={ListOrdered} size={16} />
        <span>本策略活动单（按账户）</span>
      </h3>
      {d.accounts.length === 0 ? (
        <p className="qp-empty-line m-0">子账本中没有该策略的账户，因而没有可查询的活动单。</p>
      ) : (
        d.accounts.map((a) => <AccountIntents key={a} accountId={a} sid={d.sid} />)
      )}
    </DetailSection>
  );
}
