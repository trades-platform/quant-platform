import { useMemo } from 'react';

import { useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import type { ViewSlot } from '@/lib/realtime';
import type {
  ActivityData,
  ActivityRow,
  AuditTailData,
  BarriersData,
  GenerationSummaryRow,
  LedgerDetailData,
  LongOperationRow,
  OperationsData,
  RiskAndQueuesData,
  RuntimeInfoData,
  StrategyCatalogData,
  StrategyCatalogItem,
  StrategyGenerationsData,
  StrategySessionRow,
  StrategySessionsData,
} from '@/types/wire';

import type { TriggerCounters, TriggerPlanSummary } from '@/components/domain/TriggerPlanPanel';

/** strategy_sessions row incl. the trigger fields the contract carries (StrategySessionView.plan_summary/triggers). */
export type SessionRow = StrategySessionRow & {
  readonly plan_summary?: TriggerPlanSummary | null;
  readonly triggers?: TriggerCounters | null;
};

export interface StrategyDetailData {
  readonly sid: string;
  readonly scopeKey: string;
  readonly keys: {
    readonly catalog: string;
    readonly generations: string;
    readonly ledger: string;
    readonly audit: string;
    readonly orders: string;
    readonly trades: string;
  };
  readonly catalog: ViewSlot<StrategyCatalogData>;
  readonly sessions: ViewSlot<StrategySessionsData>;
  readonly generations: ViewSlot<StrategyGenerationsData>;
  readonly ri: ViewSlot<RuntimeInfoData>;
  readonly rq: ViewSlot<RiskAndQueuesData>;
  readonly activeOps: ViewSlot<OperationsData>;
  readonly allOps: ViewSlot<OperationsData>;
  readonly ledger: ViewSlot<LedgerDetailData>;
  readonly barriers: ViewSlot<BarriersData>;
  readonly audit: ViewSlot<AuditTailData>;
  readonly orders: ViewSlot<ActivityData>;
  readonly trades: ViewSlot<ActivityData>;
  readonly cat: StrategyCatalogItem | null;
  readonly ses: SessionRow | null;
  readonly activeOp: LongOperationRow | null;
  readonly gens: readonly GenerationSummaryRow[];
  /** Catalog is live and proves the strategy does not exist. */
  readonly notFound: boolean;
  /** Accounts this strategy holds sub-ledgers in (from ledger_detail). */
  readonly accounts: readonly string[];
  /** This strategy's newest order and trade records (first page, newest first). */
  readonly orderRows: readonly ActivityRow[];
  readonly tradeRows: readonly ActivityRow[];
}

/** Active pauses whose scope covers this strategy (its STRATEGY key, its BOOK keys, or GLOBAL). */
export function strategyPauses(d: StrategyDetailData) {
  return (d.rq.data?.pauses ?? []).filter(
    (p) =>
      p.state === 'ACTIVE' &&
      (p.scope_key === d.scopeKey || p.scope_key.startsWith(`BOOK:${d.sid}:`) || p.scope_key === 'GLOBAL'),
  );
}

export function strategyViewKeys(sid: string) {
  return {
    catalog: viewKey('strategy_catalog', { strategy_id: sid }),
    generations: viewKey('strategy_generations', { strategy_id: sid }),
    ledger: viewKey('ledger_detail', { strategy_id: sid }),
    audit: viewKey('audit_tail', { scope: `STRATEGY:${sid}` }),
    orders: viewKey('activity', { kind: 'orders', strategy_id: sid }),
    trades: viewKey('activity', { kind: 'trades', strategy_id: sid }),
  } as const;
}

export function useStrategyDetail(sid: string): StrategyDetailData {
  const keys = useMemo(() => strategyViewKeys(sid), [sid]);
  const catalog = useView<StrategyCatalogData>(keys.catalog);
  const sessions = useView<StrategySessionsData>('strategy_sessions');
  const generations = useView<StrategyGenerationsData>(keys.generations);
  const ri = useView<RuntimeInfoData>('runtime_info');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const activeOps = useView<OperationsData>('operations?active_only=true');
  const allOps = useView<OperationsData>('operations');
  const ledger = useView<LedgerDetailData>(keys.ledger);
  const barriers = useView<BarriersData>('barriers');
  const audit = useView<AuditTailData>(keys.audit);
  const orders = useView<ActivityData>(keys.orders);
  const trades = useView<ActivityData>(keys.trades);

  const cat = catalog.data?.items.find((c) => c.strategy_id === sid) ?? null;
  const ses = (sessions.data?.items.find((s) => s.strategy_id === sid) as SessionRow | undefined) ?? null;
  const activeOp = activeOps.data?.items.find((o) => o.strategy_id === sid) ?? null;
  const gens = generations.data?.items ?? cat?.recent_generations ?? [];
  const notFound = catalog.meta !== null && catalog.status === 'ready' && !catalog.stale && cat === null;
  const accounts = useMemo(() => {
    const set = new Set<string>();
    for (const r of ledger.data?.cash_rows ?? []) set.add(r.account_id);
    for (const r of ledger.data?.position_rows ?? []) set.add(r.account_id);
    return [...set].sort();
  }, [ledger.data]);
  // The read is already strategy-scoped; the row filter also guards against a producer that ignores the scope.
  const orderRows = useMemo(() => (orders.data?.items ?? []).filter((r) => r.strategy_id === sid), [orders.data, sid]);
  const tradeRows = useMemo(() => (trades.data?.items ?? []).filter((r) => r.strategy_id === sid), [trades.data, sid]);

  return {
    sid,
    scopeKey: `STRATEGY:${sid}`,
    keys,
    catalog,
    sessions,
    generations,
    ri,
    rq,
    activeOps,
    allOps,
    ledger,
    barriers,
    audit,
    orders,
    trades,
    cat,
    ses,
    activeOp,
    gens,
    notFound,
    accounts,
    orderRows,
    tradeRows,
  };
}
