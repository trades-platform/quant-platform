import {
  Activity,
  ExternalLink,
  Landmark,
  LayoutDashboard,
  ListOrdered,
  ListTodo,
  MoonStar,
  OctagonAlert,
  ServerCog,
  ShieldCheck,
  SunMedium,
  WifiOff,
  Workflow,
  type LucideIcon,
} from 'lucide-react';
import { useEffect, useState, type ReactNode } from 'react';
import { Link, useLocation } from 'react-router';

import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { useClock, useLink, useView } from '@/hooks/useRealtime';
import { cmpDec, sumDec } from '@/lib/num';
import { applyTheme, readStoredTheme, subscribeThemeStorage, type ThemeId } from '@/lib/theme';
import { ageMsBetween, fmtAgeMs, fmtStopwatchMs } from '@/lib/time';
import type { BarriersData, OperationsData, RiskAndQueuesData, RuntimeInfoData } from '@/types/wire';

const NAV_ITEMS: readonly { to: string; label: string; icon: LucideIcon }[] = [
  { to: '/', label: '运行总览', icon: LayoutDashboard },
  { to: '/strategies', label: '策略与代次', icon: Workflow },
  { to: '/orders', label: '委托与队列', icon: ListOrdered },
  { to: '/accounts', label: '账户与门控', icon: Landmark },
  { to: '/modules', label: '内部模块', icon: ServerCog },
  { to: '/control', label: '运维控制', icon: ShieldCheck },
];

const REASON_LABELS: Record<string, string> = {
  CONSOLE_DOWN: '控制台断开',
  CAPACITY: '窗口已满（4/4）',
  CONNECTING: '连接中',
  NO_STREAM: '未接入事件流',
  STREAM_DEAD: '事件流超时',
  EXEC_CONNECTING: '连接执行根',
  EXEC_UNRESPONSIVE: '实时 · 无响应',
  EXEC_LOST: '失联',
  EXEC_STOPPED_CLEAN: '已停机（清洁）',
  EXEC_NOT_RUNNING: '未运行',
  EXEC_STALE: '数据过期',
  SUBS_PENDING: '订阅同步中',
};

function FreshnessTicker() {
  const clock = useClock();
  return (
    <span
      className="inline-flex items-center gap-1.5 font-mono text-xs text-[var(--fg-3)]"
      title="最近一次收到执行根数据距今"
    >
      <UiIcon icon={Activity} size={14} />
      <span className="qp-num">{fmtAgeMs(clock.execAgeMs)}</span>
    </span>
  );
}

function TopAlertChips({
  ri,
  holdCount,
  pauseCount,
}: {
  ri: ReturnType<typeof useView<RuntimeInfoData>>;
  holdCount: number;
  pauseCount: number;
}) {
  const clock = useClock();
  const actors = ri.data?.actors ?? [];
  const unkCount = ri.data ? sumDec(actors.map((a) => a.unknown_cnt)) : '0';
  const hasUnknown = cmpDec(unkCount, '0') > 0;
  const oldest =
    actors
      .map((a) => a.unknown_oldest_us)
      .filter((x): x is NonNullable<typeof x> => x !== null)
      .sort(cmpDec)[0] ?? null;
  const ageMs = oldest ? ageMsBetween(clock.webNowUs, oldest) : null;

  return (
    <>
      {hasUnknown ? (
        <StatusPill
          kind="UNKNOWN"
          text={`UNKNOWN ${unkCount}${ageMs !== null ? ` · ${fmtStopwatchMs(ageMs)}` : ''}`}
        />
      ) : null}
      {holdCount > 0 ? <StatusPill kind="MANUAL_HOLD" text={`屏障 ${holdCount}`} /> : null}
      {pauseCount > 0 ? <StatusPill kind="WARN" text={`暂停 ${pauseCount}`} /> : null}
    </>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const loc = useLocation();
  const link = useLink();
  const ri = useView<RuntimeInfoData>('runtime_info');
  const bars = useView<BarriersData>('barriers');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const ops = useView<OperationsData>('operations?active_only=true');

  const [theme, setTheme] = useState<ThemeId>(readStoredTheme);

  useEffect(() => subscribeThemeStorage(setTheme, () => {}), []);

  const conn = link.meta?.exec.connected ?? null;
  const env = (conn?.env ?? link.meta?.expected.env ?? '—').toUpperCase();
  const group = conn?.execution_group ?? link.meta?.expected.execution_group ?? '—';
  const dbId = conn?.db_id ?? link.meta?.expected.db_id ?? null;
  const dbTail = dbId && dbId.length >= 6 ? `…${dbId.slice(-6)}` : '—';
  const bootSeq = ri.data?.boot_seq ?? conn?.boot_seq ?? link.meta?.exec.observed_boot_seq ?? '—';

  const holdCount = bars.data ? bars.data.barriers.filter((b) => b.state !== 'VERIFIED').length : 0;
  const pauseCount = rq.data ? rq.data.pauses.filter((p) => p.state === 'ACTIVE').length : 0;
  const activeOps = ops.data?.items ?? [];

  const liveLabel = link.live
    ? `实时 · ${link.lifecycle ?? ri.data?.lifecycle.state ?? 'RUNNING'}`
    : REASON_LABELS[link.liveReason ?? ''] ?? '连接中';

  const ribbons: { tone: 'warn' | 'danger' | 'stale'; text: string }[] = [];
  if (link.transport === 'capacity') {
    ribbons.push({ tone: 'warn', text: '已有 4 个控制台窗口在线：本页未接入实时，全部视图按过期显示，30 秒后重试。' });
  } else if (link.transport === 'dead') {
    ribbons.push({ tone: 'stale', text: '控制台连接中断：正在按退避间隔重连本机 qp-web，期间全部写操作已禁用。' });
  }
  if (link.writesLocked) {
    ribbons.push({ tone: 'danger', text: 'qp-web 已热升级或重启：为防止旧前端代码误写，已锁死全部写操作，请刷新页面。' });
  }
  if (link.meta?.exec.state === 'unresponsive') {
    ribbons.push({ tone: 'stale', text: '执行根响应超时：全页视图已标为 STALE，仅允许明确窄范围的暂停或冻结。' });
  } else if (link.meta?.exec.state === 'lost') {
    ribbons.push({ tone: 'warn', text: '执行根进程仍在但控制通道失联：请使用本机 CLI 检查进程状态。' });
  } else if (link.meta?.exec.state === 'not_running') {
    ribbons.push({ tone: 'stale', text: '执行根未运行（未见清洁停机记录）：下方仅展示最近已知离线状态。' });
  }

  const switchTheme = (next: ThemeId) => {
    setTheme(applyTheme(next));
  };

  return (
    <div className="qp-shell">
      <a href="#content" className="qp-skip-link">
        跳到主要内容
      </a>

      <header className="qp-topbar" data-testid="topbar">
        <Link to="/" className="qp-brand-link">
          <span className="qp-boot-seal" aria-hidden="true">
            QP
          </span>
          <span className="qp-brand-word">量化执行台</span>
          <span className="qp-brand-sub">
            {env} · {group}
          </span>
        </Link>

        <div className="qp-ident-strip" title={dbId ? `db_id: ${dbId}` : undefined}>
          <span className="font-mono">db {dbTail}</span>
          <span>·</span>
          <span className="font-mono">boot {bootSeq}</span>
        </div>

        <span className="qp-topbar-spacer" />

        <div className="qp-topbar-pulse">
          <span data-testid="topbar-live" data-live={link.live ? 'true' : 'false'}>
            {link.live ? (
              <StatusDot tone="ok" text={liveLabel} />
            ) : (
              <StatusPill kind="STALE" text={liveLabel} />
            )}
          </span>
          <TopAlertChips ri={ri} holdCount={holdCount} pauseCount={pauseCount} />
          <FreshnessTicker />
        </div>

        <div className="qp-topbar-actions">
          <div className="qp-theme-toggle" role="group" aria-label="切换控制台主题">
            <button
              type="button"
              className="qp-theme-btn"
              aria-pressed={theme === 'warm-paper'}
              onClick={() => switchTheme('warm-paper')}
            >
              <UiIcon icon={SunMedium} size={14} />
              <span>暖纸</span>
            </button>
            <button
              type="button"
              className="qp-theme-btn"
              aria-pressed={theme === 'warm-charcoal'}
              onClick={() => switchTheme('warm-charcoal')}
            >
              <UiIcon icon={MoonStar} size={14} />
              <span>暖炭</span>
            </button>
          </div>

          <a
            href={link.meta?.web.gateway_url ?? 'http://127.0.0.1:8799/'}
            target="_blank"
            rel="noopener noreferrer"
            className="qp-l0-link"
          >
            <span>L0 Gateway</span>
            <UiIcon icon={ExternalLink} size={14} />
          </a>
        </div>
      </header>

      <aside className="qp-rail" aria-label="控制台主导航">
        <nav>
          <ul className="qp-nav-list">
            {NAV_ITEMS.map((item) => {
              const active = item.to === '/' ? loc.pathname === '/' : loc.pathname.startsWith(item.to);
              return (
                <li key={item.to}>
                  <Link
                    to={item.to}
                    className="qp-nav-item"
                    aria-current={active ? 'page' : undefined}
                    title={item.label}
                  >
                    <UiIcon icon={item.icon} size={16} />
                    <span className="qp-nav-label">{item.label}</span>
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="qp-rail-foot">
          <div className="flex items-center gap-1.5">
            <UiIcon icon={ListTodo} size={14} />
            <span>长动作：{activeOps.length} 进行中</span>
          </div>
          <div className="mt-1 font-mono">127.0.0.1 · 环回入口</div>
        </div>
      </aside>

      <div className="qp-ribbon-area">
        {ribbons.map((r, idx) => (
          <div key={idx} className="qp-ribbon" data-tone={r.tone} role="status">
            <UiIcon icon={r.tone === 'danger' ? OctagonAlert : WifiOff} size={14} />
            <span>{r.text}</span>
          </div>
        ))}
      </div>

      <div className="qp-main-wrap">
        <main id="content" tabIndex={-1} className="qp-main">
          {children}
        </main>
      </div>
    </div>
  );
}
