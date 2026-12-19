import { Gauge } from 'lucide-react';
import type { ReactNode } from 'react';
import { Link } from 'react-router';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { Num } from '@/components/domain/Num';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { cliResume, pauseKindText, statusText } from '@/lib/domain';
import { cmpDec, sumDec, toBig } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';

import { DetailSection, Kv } from './Kv';
import { recentRecords, RecentTradesTable } from './trades';
import { strategyPauses, type StrategyDetailData } from './useStrategyDetail';

export type DetailTab = 'overview' | 'targets' | 'versions' | 'runtime';

const RECENT_ROWS = 5;
const WORKING_TARGET_STATES = new Set(['ACCEPTED', 'WORKING']);

function TabLink({ to, label, onTab }: { to: DetailTab; label: string; onTab: (tab: DetailTab) => void }) {
  return (
    <button type="button" className="qp-section-link" onClick={() => onTab(to)} data-testid={`goto-${to}`}>
      {label} →
    </button>
  );
}

function SubHead({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <h3 className="m-0 text-[13px] font-semibold">{title}</h3>
      {children ? <span className="ml-auto inline-flex items-center gap-3">{children}</span> : null}
    </div>
  );
}

/** Sign-coloured money: A-share convention, red up / green down; zero and unknown stay neutral. */
function PnL({ value }: { value: string | null }) {
  if (value === null) return <Num kind="e4" value={null} />;
  const c = cmpDec(value, '0');
  if (c > 0) return <Num kind="e4" signed value={value} dir="up" />;
  if (c < 0) return <Num kind="e4" signed value={value} dir="down" />;
  return <Num kind="e4" signed value={value} />;
}

function Metric({ label, value, sub, testId }: { label: string; value: ReactNode; sub?: ReactNode; testId?: string }) {
  return (
    <div className="qp-metric-cell" data-testid={testId}>
      <div className="qp-metric-label">{label}</div>
      <div className="qp-metric-value">{value}</div>
      {sub ? <div className="qp-metric-sub">{sub}</div> : null}
    </div>
  );
}

/**
 * What a trader checks first: is it trading (and if not, why), cash and P&L, and the latest orders and fills.
 * Internal scheduling detail (targets, generations, plans) lives in the other tabs.
 */
export function OverviewSection({ d, onTab }: { d: StrategyDetailData; onTab: (tab: DetailTab) => void }) {
  const { cat, ses } = d;
  const targets = ses?.current_targets ?? [];
  const pauses = strategyPauses(d);
  const cliPauses = pauses.filter((p) => p.kind !== 'MANUAL');
  const manualPauses = pauses.filter((p) => p.kind === 'MANUAL');
  const blocked = targets.filter((t) => t.blocked.length > 0);
  const working = targets.filter((t) => WORKING_TARGET_STATES.has(t.state)).length;
  const child = (d.ri.data?.children ?? []).find((c) => c.kind === 'strategy' && c.name === d.sid) ?? null;
  const live = ses?.process.proc_state === 'LIVE';
  const wantsRun = cat?.desired_state === 'RUNNING';

  const trading =
    pauses.length > 0 ? (
      <StatusPill kind="WARN" text={`已暂停（${pauses.length}）`} />
    ) : blocked.length > 0 ? (
      <StatusPill kind="WARN" text={`目标受阻（${blocked.length}）`} />
    ) : wantsRun && !live ? (
      <StatusPill kind="DANGER" text="应运行但进程不在" />
    ) : live ? (
      <StatusDot tone="ok" text="正常" />
    ) : (
      <StatusDot tone="muted" text="已停止" />
    );

  const issues: { key: string; text: string }[] = [];
  for (const p of pauses) issues.push({ key: `pause-${p.pause_id}`, text: `${pauseKindText(p.kind)}暂停 ${p.pause_id}：${p.reason}` });
  for (const t of blocked) {
    issues.push({ key: `blk-${t.book}-${t.generation}-${t.target_id}`, text: `目标 #${t.target_id} 受阻：${t.blocked.join(', ')}` });
  }
  if (cat?.cleared === false) issues.push({ key: 'cleared', text: '旧单未清：上次停止尚未核验清空' });
  if (cat?.stop_reason) issues.push({ key: 'stop', text: `停止原因：${cat.stop_reason}` });
  if (child?.last_exit_reason) issues.push({ key: 'exit', text: `最近退出原因：${child.last_exit_reason}` });

  const ledgerReady = d.ledger.meta !== null;
  const cash = d.ledger.data?.cash_rows ?? [];
  const positions = (d.ledger.data?.position_rows ?? []).filter((p) => cmpDec(p.total_qty, '0') !== 0);
  const sum = (pick: (r: (typeof cash)[number]) => string) => (ledgerReady ? sumDec(cash.map(pick)) : null);
  const costE4 = ledgerReady ? positions.reduce((acc, p) => acc + toBig(p.total_qty) * toBig(p.avg_cost_e4), 0n).toString() : null;
  const recent = recentRecords(d.orderRows, d.tradeRows, RECENT_ROWS);
  const activityLoading = d.orders.meta === null && d.trades.meta === null;

  return (
    <DetailSection id="overview" title="概览" icon={<UiIcon icon={Gauge} size={16} />}>
      <SubHead title="交易状态" />
      <Kv
        label="交易状态"
        rows={[
          { k: '交易', v: trading },
          {
            k: '进程',
            v: ses ? (
              <StatusDot
                tone={live ? 'ok' : 'muted'}
                text={ses.host_state ? `${statusText(ses.process.proc_state)} · ${statusText(ses.host_state)}` : statusText(ses.process.proc_state)}
              />
            ) : (
              <StatusPill kind="UNOBSERVED" text="无会话行" />
            ),
          },
          { k: '执行中目标', v: <Num value={`${working}`} /> },
          { k: '最近心跳', v: fmtTsUs(ses?.last_hb_us) },
        ]}
      />
      {issues.length > 0 ? (
        <ul className="m-0 flex list-none flex-col gap-1 p-0" aria-label="需要关注" data-testid="overview-issues">
          {issues.map((i) => (
            <li key={i.key} className="qp-why m-0">
              {i.text}
            </li>
          ))}
        </ul>
      ) : null}
      {manualPauses.length > 0 ? (
        <p className="m-0 text-[13px] text-[var(--fg-2)]">
          生效人工暂停 {manualPauses.map((p) => p.pause_id).join(', ')}：解除需 Tier A 双锁预览，
          <Link to="/control" className="qp-section-link">
            前往运维
          </Link>
        </p>
      ) : null}
      {cliPauses.map((p) => (
        <CliCommandCard key={p.pause_id} title={`解除${pauseKindText(p.kind)}暂停 ${p.pause_id}（仅限主机 CLI）`} command={cliResume(p)} />
      ))}

      <SubHead title="资金与收益">{d.ledger.stale && ledgerReady ? <StatusPill kind="STALE" /> : null}</SubHead>
      <div className="qp-metric-ribbon" aria-label="资金与收益" data-testid="overview-money">
        <Metric label="已实现盈亏" value={<PnL value={sum((r) => r.realized_pnl_e4)} />} testId="metric-realized-pnl" />
        <Metric label="浮动盈亏" value={<span className="qp-kv-null">—</span>} sub="后端视图暂未提供（无行情价）" testId="metric-unrealized-pnl" />
        <Metric
          label="已结算现金"
          value={<Num kind="e4" value={sum((r) => r.settled_cash_e4)} />}
          sub={
            <>
              资金上限 <Num kind="e4" value={sum((r) => r.budget_cap_e4)} />
            </>
          }
        />
        <Metric label="持仓成本" value={<Num kind="e4" value={costE4} />} sub={`持仓 ${positions.length} 只`} testId="metric-position-cost" />
      </div>
      <Kv
        label="资金明细"
        rows={[
          { k: '委托冻结', v: <Num kind="e4" value={sum((r) => r.reserved_cash_e4)} /> },
          { k: '待成交现金', v: <Num kind="e4" value={sum((r) => r.pending_fill_cash_e4)} /> },
          { k: '预估费用', v: <Num kind="e4" value={sum((r) => r.fee_est_e4)} /> },
          { k: '账户', v: <Num value={ledgerReady ? `${d.accounts.length}` : null} /> },
        ]}
      />

      <SubHead title="最近委托与成交">
        <TabLink to="targets" label="查看全部交易" onTab={onTab} />
      </SubHead>
      <RecentTradesTable records={recent} label="最近委托与成交" emptyText={activityLoading ? '正在读取…' : '本策略暂无委托或成交'} />
    </DetailSection>
  );
}
