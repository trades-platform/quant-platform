import { CirclePause, ListTodo, Play, Power, RotateCw, Workflow } from 'lucide-react';
import { Link } from 'react-router';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { Num } from '@/components/domain/Num';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { cliResume, statusText } from '@/lib/domain';
import { fmtTsUs } from '@/lib/time';

import { DetailSection, Kv } from './Kv';
import { resultText } from './strategyWrites';
import type { StratActionKind, StrategyActions } from './useStrategyActions';
import type { StrategyDetailData } from './useStrategyDetail';

const BUTTONS: readonly { kind: StratActionKind; label: string; icon: typeof Play; variant: 'danger-outline' | 'default' }[] = [
  { kind: 'start', label: '启动…', icon: Play, variant: 'danger-outline' },
  { kind: 'stop', label: '停止…', icon: Power, variant: 'default' },
  { kind: 'restart', label: '重启…', icon: RotateCw, variant: 'default' },
  { kind: 'pause', label: '暂停此策略…', icon: CirclePause, variant: 'default' },
];

/** Pauses whose scope covers this strategy (its STRATEGY key, its BOOK keys, or GLOBAL). */
export function strategyPauses(d: StrategyDetailData) {
  return (d.rq.data?.pauses ?? []).filter(
    (p) =>
      p.state === 'ACTIVE' &&
      (p.scope_key === d.scopeKey || p.scope_key.startsWith(`BOOK:${d.sid}:`) || p.scope_key === 'GLOBAL'),
  );
}

export function SummarySection({ d, actions }: { d: StrategyDetailData; actions: StrategyActions }) {
  const { cat, ses } = d;
  const running = cat?.desired_state === 'RUNNING';
  const visible = BUTTONS.filter((b) => (b.kind === 'start' ? !running : b.kind === 'pause' ? true : running));
  const gates = visible.map((b) => ({ ...b, g: actions.gate(b.kind) }));
  const cliPauses = strategyPauses(d).filter((p) => p.kind !== 'MANUAL');
  const manualPauses = strategyPauses(d).filter((p) => p.kind === 'MANUAL');

  return (
    <DetailSection num="01" id="summary" title="概要与生命周期" icon={<UiIcon icon={Workflow} size={16} />}>
      <Kv
        label="策略概要"
        rows={[
          { k: '期望状态', v: cat ? `${cat.desired_state ?? '—'}` : null },
          { k: 'desired_ver', v: <Num value={cat?.desired_ver} /> },
          { k: '激活代次', v: <Num value={cat?.active_generation} /> },
          { k: '最新代次', v: <Num value={cat?.latest_generation} /> },
          { k: 'book_ver', v: <Num value={cat?.book_ver} /> },
          { k: '旧单', v: cat ? (cat.cleared === false ? <StatusPill kind="STALE" text="未清" /> : '已清') : null },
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
          { k: '停止原因', v: cat?.stop_reason ?? '—' },
          {
            k: '上次运行',
            v: cat?.last_run ? `boot ${cat.last_run.boot_seq} · #${cat.last_run.generation} · ${cat.last_run.prev_exit ?? '—'}` : '—',
          },
        ]}
      />

      {d.activeOp ? (
        <p className="m-0 inline-flex items-center gap-2 text-[13px]" role="status" data-testid="active-op">
          <UiIcon icon={ListTodo} size={16} />
          <span className="font-mono">
            进行中长动作 {d.activeOp.action} · {d.activeOp.phase} · {d.activeOp.operation_id}
          </span>
        </p>
      ) : null}

      <div className="flex flex-wrap items-center gap-2" role="group" aria-label="生命周期操作">
        {gates.map(({ kind, label, icon, variant, g }) => (
          <Button
            key={kind}
            variant={variant}
            disabled={!g.enabled}
            aria-describedby={g.enabled ? undefined : `sd-why-${kind}`}
            data-testid={`btn-${kind}`}
            data-tier={g.tier}
            onClick={() => actions.open(kind)}
          >
            <UiIcon icon={icon} size={16} />
            <span>{label}</span>
          </Button>
        ))}
      </div>
      {gates.some((x) => !x.g.enabled) ? (
        <ul className="m-0 flex list-none flex-col gap-1 p-0">
          {gates
            .filter((x) => !x.g.enabled)
            .map((x) => (
              <li key={x.kind} id={`sd-why-${x.kind}`} className="qp-why m-0">
                {x.label.replace('…', '')}：{x.g.reason}
              </li>
            ))}
        </ul>
      ) : null}

      {actions.result ? (
        <p
          className="m-0 font-semibold"
          role="status"
          data-testid="write-result"
          data-outcome={actions.result.outcome}
        >
          {resultText(actions.result)}
        </p>
      ) : null}

      {manualPauses.length > 0 ? (
        <p className="m-0 text-[13px] text-[var(--fg-2)]">
          生效 MANUAL 暂停 {manualPauses.map((p) => p.pause_id).join(', ')}：解除需 Tier A 双锁预览，
          <Link to="/control" className="qp-section-link">
            前往运维
          </Link>
        </p>
      ) : null}
      {cliPauses.map((p) => (
        <CliCommandCard key={p.pause_id} title={`解除 ${p.kind} 暂停 ${p.pause_id}（仅限主机 CLI）`} command={cliResume(p)} />
      ))}
    </DetailSection>
  );
}
