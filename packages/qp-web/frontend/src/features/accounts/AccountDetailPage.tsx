import type { ColumnDef } from '@tanstack/react-table';
import { ArrowLeft, BookOpen, CirclePause, Landmark, ShieldAlert, TriangleAlert } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link } from 'react-router';

import { BarrierTable, isOpenBarrier } from '@/components/domain/BarrierTable';
import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { ColumnFracProvider, useColumnFrac } from '@/components/domain/ColumnFrac';
import { DataTable } from '@/components/domain/DataTable';
import { KeyValueList } from '@/components/domain/KeyValueList';
import { Num } from '@/components/domain/Num';
import { GateBadge } from '@/components/domain/ObsBadge';
import { AccountIntents } from '@/components/domain/OpenIntentsPanel';
import { FreezeAction, PauseAction } from '@/components/domain/OpsWrites';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { PauseTable } from '@/components/domain/PauseTable';
import { StatusPill } from '@/components/domain/StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { UiIcon } from '@/components/ui/UiIcon';
import { ResumeManualDialog, type ResumeManualPause } from '@/features/resume-manual';
import { useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { cmpDec, columnFracDigits, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type {
  AccountGatesData,
  AnomalyRow,
  BarriersData,
  BaselinesData,
  BookCashRow,
  BookLedgerData,
  BookPositionRow,
  LedgerDetailData,
  PlatformConfigData,
  ReplayMarkRow,
  RiskAndQueuesData,
  RuntimeInfoData,
  WatermarkRow,
} from '@/types/wire';

type CashKey =
  | 'budget_cap_e4'
  | 'settled_cash_e4'
  | 'reserved_cash_e4'
  | 'pending_fill_cash_e4'
  | 'fee_est_e4'
  | 'fee_settled_e4'
  | 'realized_pnl_e4';

const CASH_KEYS: readonly CashKey[] = [
  'budget_cap_e4',
  'settled_cash_e4',
  'reserved_cash_e4',
  'pending_fill_cash_e4',
  'fee_est_e4',
  'fee_settled_e4',
  'realized_pnl_e4',
];

const CASH_LABEL: Record<CashKey, string> = {
  budget_cap_e4: '预算上限',
  settled_cash_e4: '结算现金',
  reserved_cash_e4: '预占',
  pending_fill_cash_e4: '待成交',
  fee_est_e4: '预估费用',
  fee_settled_e4: '已结费用',
  realized_pnl_e4: '已实现盈亏',
};

function CashCell({ col, v }: { col: CashKey; v: string }) {
  const signed = col === 'realized_pnl_e4';
  const dir = signed ? (cmpDec(v, '0') > 0 ? 'up' : cmpDec(v, '0') < 0 ? 'down' : undefined) : undefined;
  return <Num kind="e4" value={v} frac={useColumnFrac(col) ?? 2} signed={signed} {...(dir ? { dir } : {})} />;
}

export const CASH_COLUMNS: ColumnDef<BookCashRow, unknown>[] = [
  { accessorKey: 'strategy_id', header: '策略', cell: (c) => <code>{c.row.original.strategy_id}</code> },
  { accessorKey: 'book', header: 'book', cell: (c) => <code>{c.row.original.book}</code> },
  ...CASH_KEYS.map(
    (k): ColumnDef<BookCashRow, unknown> => ({
      accessorKey: k,
      header: CASH_LABEL[k],
      sortingFn: decSortingFn,
      meta: { numeric: true },
      cell: (c) => <CashCell col={k} v={c.row.original[k]} />,
    }),
  ),
  {
    accessorKey: 'commission_obs_missing_cnt',
    header: '佣金缺观测',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.commission_obs_missing_cnt} />,
  },
];

type QtyKey = 'total_qty' | 'yesterday_sellable_qty' | 'today_bought_qty' | 'reserved_sell_qty' | 'pending_fill_signed_qty';
const QTY_COLS: readonly [QtyKey, string][] = [
  ['total_qty', '总量'],
  ['yesterday_sellable_qty', '昨可卖'],
  ['today_bought_qty', '今买入'],
  ['reserved_sell_qty', '预占卖'],
  ['pending_fill_signed_qty', '待成交（带号）'],
];

function AvgCostCell({ v }: { v: string }) {
  return <Num kind="price" value={v} frac={useColumnFrac('avg_cost_e4') ?? 2} />;
}

export const POSITION_COLUMNS: ColumnDef<BookPositionRow, unknown>[] = [
  { accessorKey: 'strategy_id', header: '策略', cell: (c) => <code>{c.row.original.strategy_id}</code> },
  { accessorKey: 'book', header: 'book', cell: (c) => <code>{c.row.original.book}</code> },
  { accessorKey: 'symbol', header: '标的', cell: (c) => <code>{c.row.original.symbol}</code> },
  ...QTY_COLS.map(
    ([k, label]): ColumnDef<BookPositionRow, unknown> => ({
      accessorKey: k,
      header: label,
      sortingFn: decSortingFn,
      meta: { numeric: true },
      cell: (c) => <Num value={c.row.original[k]} signed={k === 'pending_fill_signed_qty'} />,
    }),
  ),
  {
    accessorKey: 'avg_cost_e4',
    header: '均价',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <AvgCostCell v={c.row.original.avg_cost_e4} />,
  },
];

const ANOMALY_COLUMNS: ColumnDef<AnomalyRow, unknown>[] = [
  { accessorKey: 'anomaly_id', header: '#', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.anomaly_id} /> },
  { accessorKey: 'kind', header: '类型', cell: (c) => <StatusPill kind="WARN" text={c.row.original.kind} /> },
  { accessorKey: 'symbol', header: '标的', cell: (c) => c.row.original.symbol ?? '—' },
  { accessorKey: 'detected_us', header: '发现', sortingFn: decSortingFn, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.detected_us)}</span> },
];

const WATERMARK_COLUMNS: ColumnDef<WatermarkRow, unknown>[] = [
  { accessorKey: 'segment', header: '段', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.segment} /> },
  { accessorKey: 'verified_seq', header: 'verified', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.verified_seq} /> },
  { accessorKey: 'replay_head_seq', header: 'replay head', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.replay_head_seq} /> },
  { accessorKey: 'last_applied_seq', header: 'applied', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.last_applied_seq} /> },
  { accessorKey: 'verified_by', header: '核验方式' },
  { id: 'observe_all', header: 'observe_all', enableSorting: false, cell: (c) => (c.row.original.observe_all === null ? '—' : String(c.row.original.observe_all)) },
];

const MARK_COLUMNS: ColumnDef<ReplayMarkRow, unknown>[] = [
  { accessorKey: 'segment', header: '段', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.segment} /> },
  { accessorKey: 'broker_session_gen', header: 'session_gen', cell: (c) => <code>{c.row.original.broker_session_gen}</code> },
  { accessorKey: 'cursor_seq', header: 'cursor', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.cursor_seq} /> },
  {
    accessorKey: 'trusted_origin',
    header: 'trusted_origin',
    cell: (c) => (c.row.original.trusted_origin ? '是' : <StatusPill kind="WARN" text="否" />),
  },
  { accessorKey: 'recorded_us', header: '记录', sortingFn: decSortingFn, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.recorded_us)}</span> },
];

function AccountNotFound({ accountId }: { accountId: string }) {
  return (
    <section aria-label="未知账户" className="qp-page" data-testid="account-not-found">
      <PageMasthead
        eyebrow="账户与门控"
        title={`账户 ${accountId}`}
        sub={
          <>
            当前平台的 <code>account_gates</code> 中没有账户 <code>{accountId}</code>。
          </>
        }
        actions={
          <Link to="/accounts" className="qp-btn">
            <UiIcon icon={ArrowLeft} size={14} />
            <span>返回账户列表</span>
          </Link>
        }
      />
    </section>
  );
}

function LedgerSection({ accountId }: { accountId: string }) {
  const slot = useView<BookLedgerData>(viewKey('book_ledger', { account_id: accountId }));
  const cash = useMemo(() => slot.data?.cash_rows ?? [], [slot.data]);
  const pos = useMemo(() => slot.data?.position_rows ?? [], [slot.data]);
  const frame = useViewFrame(slot, { isEmpty: cash.length === 0 && pos.length === 0 });
  const frac = useMemo(() => {
    const out: Record<string, number> = { avg_cost_e4: columnFracDigits(pos.map((r) => r.avg_cost_e4), 4, 2) };
    for (const k of CASH_KEYS) out[k] = columnFracDigits(cash.map((r) => r[k]), 4, 2);
    return out;
  }, [cash, pos]);
  const stale = frameIsStale(frame.state);
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="ledger"
      title={
        <>
          <UiIcon icon={BookOpen} size={16} />
          <span>子账本：现金与持仓</span>
        </>
      }
      emptyText="该账户没有子账本记录"
    >
      <ColumnFracProvider value={frac}>
        <h3 className="qp-sub-title">现金（逐子账本）</h3>
        <DataTable data={cash} columns={CASH_COLUMNS} getRowId={(r) => `${r.strategy_id}:${r.book}`} label="子账本现金" stale={stale} emptyText="没有现金行" />
        <h3 className="qp-sub-title">持仓（逐子账本）</h3>
        <DataTable
          data={pos}
          columns={POSITION_COLUMNS}
          getRowId={(r) => `${r.strategy_id}:${r.book}:${r.symbol}`}
          label="子账本持仓"
          stale={stale}
          emptyText="没有持仓"
        />
      </ColumnFracProvider>
      <p className="qp-note-line">子账本合计不等于柜台物理资产；未分配部分见下方 UNALLOCATED，不做反推。</p>
    </ViewFrame>
  );
}

function UnallocatedSection({ accountId }: { accountId: string }) {
  const slot = useView<LedgerDetailData>('ledger_detail');
  const un = (slot.data?.unallocated ?? []).filter((u) => u.account_id === accountId);
  const locks = (slot.data?.direction_locks ?? []).filter((l) => l.account_id === accountId);
  const frame = useViewFrame(slot);
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="unallocated"
      title={
        <>
          <UiIcon icon={BookOpen} size={16} />
          <span>UNALLOCATED 与方向锁</span>
        </>
      }
    >
      <KeyValueList
        rows={[
          ['UNALLOCATED 现金', un.length === 0 ? '无' : <span className="qp-num-list">{un.map((u, i) => <Num key={i} kind="e4" value={u.cash_delta_e4} signed />)}</span>],
          [
            'UNALLOCATED 持仓',
            un.flatMap((u) => u.positions).length === 0 ? '无' : (
              <span className="qp-code-text">
                {un
                  .flatMap((u) => u.positions)
                  .map(([sym, q]) => `${sym} ${q}`)
                  .join(' · ')}
              </span>
            ),
          ],
          [
            '方向锁',
            locks.length === 0 ? '无' : (
              <span className="qp-code-text">{locks.map((l) => `${l.symbol} ${l.side} #${l.local_order_id}`).join(' · ')}</span>
            ),
          ],
        ]}
      />
    </ViewFrame>
  );
}

export function AccountDetailPage({ accountId }: { accountId: string }) {
  const gates = useView<AccountGatesData>('account_gates');
  const cfg = useView<PlatformConfigData>('platform_config');
  const ri = useView<RuntimeInfoData>('runtime_info');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const bars = useView<BarriersData>('barriers');
  const base = useView<BaselinesData>('baselines');
  const [resumeTarget, setResumeTarget] = useState<ResumeManualPause | null>(null);

  const gate = gates.data?.items.find((g) => g.account_id === accountId) ?? null;
  const gateFrame = useViewFrame(gates, { isEmpty: gate === null });
  const myPauses = (rq.data?.pauses ?? []).filter(
    (p) => p.scope_key === `ACCOUNT:${accountId}` || p.scope_key === 'GLOBAL',
  );
  const myBars = (bars.data?.barriers ?? []).filter((b) => b.account_id === accountId);
  const rqFrame = useViewFrame(rq, { isEmpty: myPauses.length === 0 });
  const barFrame = useViewFrame(bars, { isEmpty: myBars.length === 0 });
  const anomalyRows = (base.data?.open_anomalies ?? []).filter((a) => a.account_id === accountId && !a.resolved);
  const baseFrame = useViewFrame(base, { isEmpty: anomalyRows.length === 0 });

  if (gates.data && gate === null) return <AccountNotFound accountId={accountId} />;

  const caps = ri.data?.caps?.find((c) => c.account_id === accountId) ?? null;
  const stat = cfg.data?.accounts.find((a) => a.account_id === accountId) ?? null;
  const actor = ri.data?.actors.find((a) => a.account_id === accountId) ?? null;
  const queue = rq.data?.queues?.find((q) => q.account_id === accountId) ?? null;
  const pauses = myPauses;
  const openBars = myBars.filter(isOpenBarrier);
  const marks = (bars.data?.replay_marks ?? []).filter((m) => m.account_id === accountId);
  const wms = (bars.data?.watermarks ?? []).filter((w) => w.account_id === accountId);
  const anomalies = anomalyRows;
  const unknown = gate ? cmpDec(gate.unknown_cnt, '0') > 0 : false;

  return (
    <section aria-label={`账户 ${accountId}`} className="qp-page">
      <PageMasthead
        eyebrow={
          <>
            <Link to="/accounts" className="qp-inline-link">
              账户与门控
            </Link>{' '}
            / {accountId}
          </>
        }
        title={`账户 ${accountId}`}
        sub="交易门、子账本、活动单与屏障；冻结与暂停只关门（窄范围），解除 MANUAL 暂停走开门双锁，屏障只经主机 CLI 关闭。"
        actions={
          <span className="qp-action-row">
            <FreezeAction accountId={accountId} />
            <PauseAction scopeKey={`ACCOUNT:${accountId}`} label="暂停账户…" />
          </span>
        }
      />

      <div className="qp-stack">
        <ViewFrame
          {...gateFrame}
          className="qp-panel-quiet"
          testId="account-gate"
          title={
            <>
              <UiIcon icon={Landmark} size={16} />
              <span>交易门与能力</span>
            </>
          }
        >
          {gate ? (
            <div className="qp-two-col">
              <KeyValueList
                rows={[
                  ['交易门', <GateBadge open={gate.gate_open} />],
                  ['类型', gate.account_type],
                  ['就绪度', gate.readiness],
                  [
                    'UNKNOWN',
                    unknown ? <StatusPill kind="UNKNOWN" text={`${gate.unknown_cnt} · 新单门已即时关闭`} /> : <Num value={gate.unknown_cnt} />,
                  ],
                  ['未闭屏障', <Num value={gate.open_barriers} />],
                  ['门控原因', gate.reasons.length > 0 ? <span className="qp-code-text">{gate.reasons.join(', ')}</span> : null],
                  ['邮箱深度', <Num value={actor?.mailbox_depth ?? null} />],
                  [
                    '撤单队列 P0/P1/P2/P3',
                    queue ? <span className="qp-num">{`${queue.p0} / ${queue.p1} / ${queue.p2} / ${queue.p3}`}</span> : null,
                  ],
                  ['撤单令牌', <Num kind="e4" value={queue?.tokens_e4 ?? null} />],
                ]}
              />
              <KeyValueList
                rows={[
                  ['实体', stat ? <code>{stat.entity_id}</code> : null],
                  ['资本上限', <Num kind="e4" value={stat?.capital_cap_e4 ?? null} />],
                  ['启用业务', stat ? <span className="qp-code-text">{stat.enabled_biz.join(' · ')}</span> : null],
                  ['价格类型', caps ? <span className="qp-code-text">{caps.price_types.join(' · ')}</span> : null],
                  ['市场 / 品种', caps ? <span className="qp-code-text">{`${caps.markets.join(' · ')} / ${caps.instrument_classes.join(' · ')}`}</span> : null],
                  ['下单 / 撤单 每分钟', caps ? <span className="qp-num">{`${caps.orders_per_min} / ${caps.cancels_per_min}`}</span> : null],
                ]}
              />
            </div>
          ) : null}
        </ViewFrame>

        <ViewFrame
          {...rqFrame}
          className="qp-panel-quiet"
          testId="account-pauses"
          title={
            <>
              <UiIcon icon={CirclePause} size={16} />
              <span>作用于本账户的暂停（含 GLOBAL）</span>
              <span className="qp-section-count">{pauses.filter((p) => p.state === 'ACTIVE').length} 生效</span>
            </>
          }
          emptyText="没有作用于本账户或 GLOBAL 的暂停"
        >
          <PauseTable rows={pauses} stale={frameIsStale(rqFrame.state)} label="本账户暂停" onResume={setResumeTarget} />
        </ViewFrame>

        <ViewFrame
          {...barFrame}
          className="qp-panel-quiet"
          testId="account-barriers"
          title={
            <>
              <UiIcon icon={ShieldAlert} size={16} />
              <span>屏障</span>
              <span className="qp-section-count">{openBars.length} 未闭</span>
            </>
          }
          emptyText="该账户没有屏障"
        >
          <BarrierTable rows={myBars} stale={frameIsStale(barFrame.state)} label="本账户屏障" />
          {openBars.map((b) => (
            <CliCommandCard
              key={b.barrier_id}
              title={`关闭屏障 #${b.barrier_id}（仅主机 CLI，需柜台证据）`}
              spec={{ kind: 'barrier-close', barrier: b }}
            />
          ))}
          {marks.length + wms.length > 0 ? (
            <div className="qp-two-col">
              <div>
                <h3 className="qp-sub-title">核验水位</h3>
                <DataTable data={wms} columns={WATERMARK_COLUMNS} getRowId={(w) => `${w.segment}`} label="核验水位" stale={frameIsStale(barFrame.state)} />
              </div>
              <div>
                <h3 className="qp-sub-title">回放标记</h3>
                <DataTable data={marks} columns={MARK_COLUMNS} getRowId={(m) => `${m.segment}:${m.broker_session_gen}`} label="回放标记" stale={frameIsStale(barFrame.state)} />
              </div>
            </div>
          ) : null}
        </ViewFrame>

        <LedgerSection accountId={accountId} />
        <UnallocatedSection accountId={accountId} />
        <AccountIntents accountId={accountId} />

        <ViewFrame
          {...baseFrame}
          className="qp-panel-quiet"
          testId="account-anomalies"
          title={
            <>
              <UiIcon icon={TriangleAlert} size={16} />
              <span>未核销对账异常</span>
              <span className="qp-section-count">{anomalies.length}</span>
            </>
          }
          emptyText="该账户没有未核销的对账异常"
        >
          <DataTable data={anomalies} columns={ANOMALY_COLUMNS} getRowId={(a) => a.anomaly_id} label="对账异常" stale={frameIsStale(baseFrame.state)} />
        </ViewFrame>
      </div>
      <ResumeManualDialog pause={resumeTarget} onClose={() => setResumeTarget(null)} />
    </section>
  );
}
