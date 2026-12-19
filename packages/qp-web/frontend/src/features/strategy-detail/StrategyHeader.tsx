import { CirclePause, FilePlus2, ListTodo, Play, Power, RotateCw } from 'lucide-react';
import { Link } from 'react-router';

import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { statusText, strategyDeployHref } from '@/lib/domain';

import { resultText } from './strategyWrites';
import type { StratActionKind, StrategyActions } from './useStrategyActions';
import type { StrategyDetailData } from './useStrategyDetail';

const BUTTONS: readonly { kind: StratActionKind; label: string; icon: typeof Play; variant: 'danger-outline' | 'default' }[] = [
  { kind: 'start', label: '启动…', icon: Play, variant: 'danger-outline' },
  { kind: 'stop', label: '停止…', icon: Power, variant: 'default' },
  { kind: 'restart', label: '重启…', icon: RotateCw, variant: 'default' },
  { kind: 'pause', label: '暂停此策略…', icon: CirclePause, variant: 'default' },
];

function desiredText(state: string | null | undefined): string {
  return state === 'RUNNING' ? '期望运行' : state === 'STOPPED' ? '期望停止' : `期望 ${state ?? '—'}`;
}

/** Process state as one badge; a strategy that should run but has no live process is a warning. */
function ProcessBadge({ d }: { d: StrategyDetailData }) {
  const { cat, ses } = d;
  if (!ses) return <StatusPill kind="UNOBSERVED" text="无会话行" />;
  const proc = ses.process.proc_state;
  const text = ses.host_state ? `${statusText(proc)} · ${statusText(ses.host_state)}` : statusText(proc);
  if (proc === 'LIVE') return <StatusDot tone="ok" text={text} />;
  return cat?.desired_state === 'RUNNING' ? <StatusPill kind="WARN" text={text} /> : <StatusDot tone="muted" text={text} />;
}

/** Pinned above the tabs: identity, state, active generation and the lifecycle actions with their gate reasons. */
export function StrategyHeader({ d, actions }: { d: StrategyDetailData; actions: StrategyActions }) {
  const { cat } = d;
  const running = cat?.desired_state === 'RUNNING';
  const visible = BUTTONS.filter((b) => (b.kind === 'start' ? !running : b.kind === 'pause' ? true : running));
  const gates = visible.map((b) => ({ ...b, g: actions.gate(b.kind) }));
  const active = cat?.active_generation ?? null;
  const latest = cat?.latest_generation ?? null;

  return (
    <section className="qp-panel-quiet flex flex-col gap-3 pb-4 pt-3" aria-label="策略状态与操作" data-section="header" data-testid="strategy-header">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-[13px]">
        <strong className="font-mono text-[15px]" data-testid="strategy-id">
          {d.sid}
        </strong>
        <ProcessBadge d={d} />
        <span className="text-[var(--fg-2)]">{cat ? desiredText(cat.desired_state) : '—'}</span>
        <span data-testid="strategy-active-gen">
          激活代次 <span className="font-mono">{active !== null ? `#${active}` : '无'}</span>
          {latest !== null && latest !== active ? <span className="text-[var(--fg-3)]">（最新 #{latest}）</span> : null}
        </span>
        {d.catalog.stale && d.catalog.meta !== null ? <StatusPill kind="STALE" /> : null}
        {d.activeOp ? (
          <span className="inline-flex items-center gap-2" role="status" data-testid="active-op">
            <UiIcon icon={ListTodo} size={16} />
            <span className="font-mono">
              进行中 {d.activeOp.action} · {d.activeOp.phase}
            </span>
          </span>
        ) : null}
      </div>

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
        <Link to={strategyDeployHref(d.sid)} className="qp-btn" data-testid="link-deploy">
          <UiIcon icon={FilePlus2} size={16} />
          <span>登记新代次</span>
        </Link>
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
        <p className="m-0 font-semibold" role="status" data-testid="write-result" data-outcome={actions.result.outcome}>
          {resultText(actions.result)}
        </p>
      ) : null}
    </section>
  );
}
