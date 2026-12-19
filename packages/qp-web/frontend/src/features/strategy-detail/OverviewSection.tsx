import { Gauge } from 'lucide-react';
import { Link } from 'react-router';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { Num } from '@/components/domain/Num';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { cliResume, pauseKindText, statusText } from '@/lib/domain';
import { cmpDec, sumDec } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';

import { DetailSection, Kv } from './Kv';
import { strategyPauses, type StrategyDetailData } from './useStrategyDetail';

export type DetailTab = 'overview' | 'targets' | 'versions' | 'runtime';

function TabLink({ to, label, onTab }: { to: DetailTab; label: string; onTab: (tab: DetailTab) => void }) {
  return (
    <button type="button" className="qp-section-link" onClick={() => onTab(to)} data-testid={`goto-${to}`}>
      {label} →
    </button>
  );
}

/** One screen: run state, the latest target, sub-ledger totals and whatever currently needs attention. */
export function OverviewSection({ d, onTab }: { d: StrategyDetailData; onTab: (tab: DetailTab) => void }) {
  const { cat, ses } = d;
  const targets = ses?.current_targets ?? [];
  const latest = targets.reduce<(typeof targets)[number] | null>(
    (best, t) => (best === null || cmpDec(t.target_id, best.target_id) > 0 ? t : best),
    null,
  );
  const cash = d.ledger.data?.cash_rows ?? [];
  const positions = d.ledger.data?.position_rows ?? [];
  const pauses = strategyPauses(d);
  const cliPauses = pauses.filter((p) => p.kind !== 'MANUAL');
  const manualPauses = pauses.filter((p) => p.kind === 'MANUAL');
  const child = (d.ri.data?.children ?? []).find((c) => c.kind === 'strategy' && c.name === d.sid) ?? null;

  const issues: { key: string; text: string }[] = [];
  for (const p of pauses) issues.push({ key: `pause-${p.pause_id}`, text: `${pauseKindText(p.kind)}暂停 ${p.pause_id}（${p.scope_key}）：${p.reason}` });
  for (const t of targets) {
    if (t.blocked.length > 0) issues.push({ key: `blk-${t.book}-${t.target_id}`, text: `目标 #${t.target_id} 阻塞：${t.blocked.join(', ')}` });
  }
  if (cat?.cleared === false) issues.push({ key: 'cleared', text: '旧单未清：上次停止尚未核验清空' });
  if (cat?.stop_reason) issues.push({ key: 'stop', text: `停止原因：${cat.stop_reason}` });
  if (child?.last_exit_reason) issues.push({ key: 'exit', text: `最近退出原因：${child.last_exit_reason}` });

  return (
    <DetailSection id="overview" title="概览" icon={<UiIcon icon={Gauge} size={16} />}>
      <Kv
        label="运行状态"
        rows={[
          {
            k: '进程',
            v: ses ? (
              <StatusDot
                tone={ses.process.proc_state === 'LIVE' ? 'ok' : 'muted'}
                text={ses.host_state ? `${statusText(ses.process.proc_state)} · ${statusText(ses.host_state)}` : statusText(ses.process.proc_state)}
              />
            ) : (
              <StatusPill kind="UNOBSERVED" text="无会话行" />
            ),
          },
          { k: '最近心跳', v: fmtTsUs(ses?.last_hb_us) },
          { k: '激活代次', v: <Num value={cat?.active_generation} /> },
          { k: '最新代次', v: <Num value={cat?.latest_generation} /> },
          { k: '旧单', v: cat ? (cat.cleared === false ? <StatusPill kind="STALE" text="未清" /> : '已清') : null },
          {
            k: '上次运行',
            v: cat?.last_run ? `boot ${cat.last_run.boot_seq} · #${cat.last_run.generation} · ${cat.last_run.prev_exit ?? '—'}` : '—',
          },
        ]}
      />

      <div className="qp-section-head">
        <h3 className="m-0 text-[13px] font-semibold">最新目标</h3>
        <TabLink to="targets" label="全部目标与账本" onTab={onTab} />
      </div>
      {latest ? (
        <Kv
          label="最新目标"
          rows={[
            { k: '目标', v: `#${latest.target_id}` },
            { k: 'book', v: latest.book },
            { k: '代次', v: `#${latest.generation}` },
            { k: '状态', v: latest.state },
            { k: '阻塞', v: latest.blocked.length > 0 ? latest.blocked.join(', ') : '无' },
          ]}
        />
      ) : (
        <p className="qp-empty-line m-0">当前没有运行目标</p>
      )}

      <h3 className="m-0 text-[13px] font-semibold">子账本</h3>
      {d.ledger.meta === null ? (
        <p className="qp-empty-line m-0">正在读取…</p>
      ) : (
        <Kv
          label="子账本合计"
          rows={[
            { k: '账户', v: <Num value={`${d.accounts.length}`} /> },
            { k: '已结算现金', v: <Num kind="e4" value={sumDec(cash.map((r) => r.settled_cash_e4))} /> },
            { k: '预占现金', v: <Num kind="e4" value={sumDec(cash.map((r) => r.reserved_cash_e4))} /> },
            { k: '待成交现金', v: <Num kind="e4" value={sumDec(cash.map((r) => r.pending_fill_cash_e4))} /> },
            { k: '已实现盈亏', v: <Num kind="e4" signed value={sumDec(cash.map((r) => r.realized_pnl_e4))} /> },
            { k: '持仓行', v: <Num value={`${positions.length}`} /> },
          ]}
        />
      )}

      <h3 className="m-0 text-[13px] font-semibold">需要关注</h3>
      {issues.length > 0 ? (
        <ul className="m-0 flex list-none flex-col gap-1 p-0" data-testid="overview-issues">
          {issues.map((i) => (
            <li key={i.key} className="qp-why m-0">
              {i.text}
            </li>
          ))}
        </ul>
      ) : (
        <p className="qp-empty-line m-0" data-testid="overview-issues">
          无
        </p>
      )}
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
    </DetailSection>
  );
}
