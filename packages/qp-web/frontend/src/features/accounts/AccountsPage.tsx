import type { ColumnDef } from '@tanstack/react-table';
import { CirclePause, Landmark, ListFilter } from 'lucide-react';
import { createContext, useContext, useMemo, useState } from 'react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { GateBadge } from '@/components/domain/ObsBadge';
import { PauseDialog } from '@/components/domain/OpsWrites';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { WriteButton } from '@/components/domain/WriteButton';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { useWriteGate } from '@/hooks/useWriteGate';
import { accountHref, statusText } from '@/lib/domain';
import { cmpDec, decSortingFn, sumDec, type DecStr } from '@/lib/num';
import type {
  AccountCapsView,
  AccountGatesData,
  LedgerDetailData,
  PlatformConfigData,
  RiskAndQueuesData,
  RuntimeInfoData,
} from '@/types/wire';

import { AccountOnboarding } from './AccountOnboarding';

export interface AccountSummaryRow {
  readonly account_id: string;
  readonly account_type: string;
  readonly gate_open: boolean;
  readonly readiness: string;
  readonly unknown_cnt: DecStr | string;
  readonly open_barriers: DecStr | string;
  readonly reasons: readonly string[];
  readonly active_pauses: string;
  readonly capital_cap_e4: string | null;
  /** Sums of the account's sub-ledger rows (never a broker physical balance); null until ledger_detail loads. */
  readonly settled_sum_e4: string | null;
  readonly reserved_sum_e4: string | null;
  readonly pending_fill_sum_e4: string | null;
}

function ReadinessCell({ v }: { v: string }) {
  return v === 'READY' ? <StatusDot tone="ok" text={statusText('READY')} /> : <StatusPill kind={v === 'OFFLINE' ? 'DANGER' : 'WARN'} text={statusText(v)} />;
}

/** Opens the page-level account pause dialog (outside the table so a refresh cannot unmount it mid-flight). */
const PauseAccountContext = createContext<((accountId: string) => void) | null>(null);

function PauseAccountCell({ accountId }: { accountId: string }) {
  const open = useContext(PauseAccountContext);
  const gate = useWriteGate({ action: 'pause', scopeKey: `ACCOUNT:${accountId}` });
  if (!open) return null;
  return <WriteButton label="暂停…" icon={CirclePause} gate={gate} onClick={() => open(accountId)} testId={`pause-${accountId}`} />;
}

const e4Cell = (key: 'capital_cap_e4' | 'settled_sum_e4' | 'reserved_sum_e4' | 'pending_fill_sum_e4'): ColumnDef<AccountSummaryRow, unknown> => ({
  accessorKey: key,
  sortingFn: decSortingFn,
  meta: { numeric: true },
  cell: (c) => <Num kind="e4" value={c.row.original[key]} />,
});

export const ACCOUNT_COLUMNS: ColumnDef<AccountSummaryRow, unknown>[] = [
  {
    accessorKey: 'account_id',
    header: '账户',
    cell: (c) => (
      <Link to={accountHref(c.row.original.account_id)} className="qp-inline-link qp-strong">
        {c.row.original.account_id}
      </Link>
    ),
  },
  { accessorKey: 'account_type', header: '类型' },
  { accessorKey: 'gate_open', header: '交易门', cell: (c) => <GateBadge open={c.row.original.gate_open} /> },
  { accessorKey: 'readiness', header: '就绪度', cell: (c) => <ReadinessCell v={c.row.original.readiness} /> },
  {
    accessorKey: 'unknown_cnt',
    header: 'UNKNOWN',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) =>
      cmpDec(c.row.original.unknown_cnt, '0') > 0 ? (
        <StatusPill kind="UNKNOWN" text={c.row.original.unknown_cnt} />
      ) : (
        <Num value={c.row.original.unknown_cnt} />
      ),
  },
  {
    accessorKey: 'open_barriers',
    header: '未闭屏障',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) =>
      cmpDec(c.row.original.open_barriers, '0') > 0 ? (
        <StatusPill kind="MANUAL_HOLD" text={c.row.original.open_barriers} />
      ) : (
        <Num value={c.row.original.open_barriers} />
      ),
  },
  {
    accessorKey: 'active_pauses',
    header: '生效暂停',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) =>
      cmpDec(c.row.original.active_pauses, '0') > 0 ? (
        <StatusPill kind="WARN" text={c.row.original.active_pauses} />
      ) : (
        <Num value={c.row.original.active_pauses} />
      ),
  },
  { ...e4Cell('settled_sum_e4'), header: '子账本结算现金合计' },
  { ...e4Cell('reserved_sum_e4'), header: '子账本预占合计' },
  { ...e4Cell('pending_fill_sum_e4'), header: '子账本待成交合计' },
  { ...e4Cell('capital_cap_e4'), header: '资本上限' },
  {
    id: 'reasons',
    header: '门控原因',
    enableSorting: false,
    cell: (c) => (c.row.original.reasons.length > 0 ? <span className="qp-code-text">{c.row.original.reasons.join(', ')}</span> : '—'),
  },
  {
    id: 'write',
    header: '止损',
    enableSorting: false,
    cell: (c) => <PauseAccountCell accountId={c.row.original.account_id} />,
  },
];

const list = (xs: readonly string[]) => (xs.length > 0 ? <span className="qp-code-text">{xs.join(' · ')}</span> : '—');

export const CAPS_COLUMNS: ColumnDef<AccountCapsView, unknown>[] = [
  { accessorKey: 'account_id', header: '账户', cell: (c) => <code>{c.row.original.account_id}</code> },
  { id: 'biz', header: '业务', enableSorting: false, cell: (c) => list(c.row.original.biz) },
  { id: 'price_types', header: '价格类型', enableSorting: false, cell: (c) => list(c.row.original.price_types) },
  { id: 'markets', header: '市场', enableSorting: false, cell: (c) => list(c.row.original.markets) },
  { id: 'classes', header: '品种', enableSorting: false, cell: (c) => list(c.row.original.instrument_classes) },
  {
    accessorKey: 'orders_per_min',
    header: '下单/分钟',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.orders_per_min} />,
  },
  {
    accessorKey: 'cancels_per_min',
    header: '撤单/分钟',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.cancels_per_min} />,
  },
];

/** Join account_gates with config caps, active account pauses and sub-ledger sums (labelled as such). */
export function buildAccountRows(
  gates: AccountGatesData | undefined,
  cfg: PlatformConfigData | undefined,
  rq: RiskAndQueuesData | undefined,
  ledger: LedgerDetailData | undefined,
): AccountSummaryRow[] {
  return (gates?.items ?? []).map((g) => {
    const mine = <T extends { readonly account_id: string }>(rows: readonly T[] | undefined) =>
      (rows ?? []).filter((r) => r.account_id === g.account_id);
    const cash = ledger ? mine(ledger.cash_rows) : null;
    const pauses = (rq?.pauses ?? []).filter((p) => p.state === 'ACTIVE' && p.scope_key === `ACCOUNT:${g.account_id}`);
    return {
      account_id: g.account_id,
      account_type: g.account_type,
      gate_open: g.gate_open,
      readiness: g.readiness,
      unknown_cnt: g.unknown_cnt,
      open_barriers: g.open_barriers,
      reasons: g.reasons,
      active_pauses: `${pauses.length}`,
      capital_cap_e4: cfg?.accounts.find((a) => a.account_id === g.account_id)?.capital_cap_e4 ?? null,
      settled_sum_e4: cash ? sumDec(cash.map((r) => r.settled_cash_e4)) : null,
      reserved_sum_e4: cash ? sumDec(cash.map((r) => r.reserved_cash_e4)) : null,
      pending_fill_sum_e4: cash ? sumDec(cash.map((r) => r.pending_fill_cash_e4)) : null,
    };
  });
}

export function AccountsPage() {
  const gates = useView<AccountGatesData>('account_gates');
  const cfg = useView<PlatformConfigData>('platform_config');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const ledger = useView<LedgerDetailData>('ledger_detail');
  const ri = useView<RuntimeInfoData>('runtime_info');
  const [pauseTarget, setPauseTarget] = useState<string | null>(null);

  const rows = useMemo(
    () => buildAccountRows(gates.data, cfg.data, rq.data, ledger.data),
    [gates.data, cfg.data, rq.data, ledger.data],
  );
  const frame = useViewFrame(gates, { isEmpty: rows.length === 0 });
  const caps = ri.data?.caps;
  const riFrame = useViewFrame(ri);

  return (
    <section aria-label="账户与交易门" className="qp-page">
      <PageMasthead
        title="账户与交易门"
      />
      <div className="qp-stack">
        <ViewFrame
          {...frame}
          className="qp-panel-quiet"
          testId="accounts-table"
          title={
            <>
              <UiIcon icon={Landmark} size={16} />
              <span>账户</span>
              <span className="qp-section-count">{rows.length}</span>
            </>
          }
          emptyText="平台未配置任何账户"
        >
          <PauseAccountContext.Provider value={setPauseTarget}>
            <DataTable data={rows} columns={ACCOUNT_COLUMNS} getRowId={(r) => r.account_id} label="账户" stale={frameIsStale(frame.state)} />
          </PauseAccountContext.Provider>
          {ledger.status === 'error' ? (
            <p className="qp-note-line">
              <StatusPill kind="UNOBSERVED" text={`子账本合计不可用 · ${ledger.errorCode ?? 'ERROR'}`} />
            </p>
          ) : null}
        </ViewFrame>

        <SubSection testId="account-caps" icon={ListFilter} title="账户静态能力（caps）" stale={frameIsStale(riFrame.state)} sampleUs={riFrame.sampleUs}>
          {caps === undefined && ri.data ? (
            <p className="qp-module-quiet">此 qp-exec 未提供账户能力字段（caps）</p>
          ) : (
            <DataTable
              data={caps ?? []}
              columns={CAPS_COLUMNS}
              getRowId={(c) => c.account_id}
              label="账户能力"
              stale={frameIsStale(riFrame.state)}
              emptyText="没有账户能力记录"
            />
          )}
        </SubSection>

        <AccountOnboarding />
      </div>
      {pauseTarget !== null ? <PauseDialog scopeKey={`ACCOUNT:${pauseTarget}`} onClose={() => setPauseTarget(null)} /> : null}
    </section>
  );
}
