import { Activity, CircleHelp, ExternalLink, MoonStar, PanelLeftOpen, SunMedium } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link } from 'react-router';

import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { UiIcon } from '@/components/ui/UiIcon';
import { useClock, useLink, useView } from '@/hooks/useRealtime';
import { statusText } from '@/lib/domain';
import { cmpDec, sumDec } from '@/lib/num';
import { applyTheme, readStoredTheme, subscribeThemeStorage, type ThemeId } from '@/lib/theme';
import { ageMsBetween, fmtAgeMsSlot, fmtStopwatchMs } from '@/lib/time';
import type { BarriersData, RiskAndQueuesData, RuntimeInfoData } from '@/types/wire';

export const LIVE_REASON_LABELS: Readonly<Record<string, string>> = {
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

/**
 * 1s leaf: the only top-bar node that re-renders every tick. The value sits in a fixed-width, right-aligned
 * tabular slot so "9.9s" → "10s" → "1m 05s" never shifts the neighbouring chips or buttons.
 */
export function FreshnessTicker() {
  const clock = useClock();
  return (
    <span className="qp-fresh" title="最近一次收到执行根数据距今" data-testid="freshness">
      <UiIcon icon={Activity} size={14} />
      <span className="qp-fresh-value">{fmtAgeMsSlot(clock.execAgeMs)}</span>
    </span>
  );
}

function UnknownChip({ ri }: { ri: RuntimeInfoData | undefined }) {
  const clock = useClock();
  const actors = ri?.actors ?? [];
  const unkCount = ri ? sumDec(actors.map((a) => a.unknown_cnt)) : '0';
  if (cmpDec(unkCount, '0') <= 0) return null;
  const oldest =
    actors
      .map((a) => a.unknown_oldest_us)
      .filter((x): x is NonNullable<typeof x> => x !== null)
      .sort(cmpDec)[0] ?? null;
  const ageMs = oldest ? ageMsBetween(clock.webNowUs, oldest) : null;
  return (
    <span className="qp-pill" data-kind="UNKNOWN" data-testid="topbar-unknown">
      <UiIcon icon={CircleHelp} size={14} />
      <span>UNKNOWN {unkCount}</span>
      {ageMs !== null ? <span className="qp-stopwatch">{fmtStopwatchMs(ageMs)}</span> : null}
    </span>
  );
}

export function TopBar({
  onOpenDrawer,
  titleSlotRef,
}: {
  onOpenDrawer: () => void;
  /** Receives the element that hosts the current route's h1 (filled by PageMasthead via a portal). */
  titleSlotRef?: (el: HTMLElement | null) => void;
}) {
  const link = useLink();
  const ri = useView<RuntimeInfoData>('runtime_info');
  const bars = useView<BarriersData>('barriers');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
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

  const liveLabel = link.live
    ? `实时 · ${statusText(link.lifecycle ?? ri.data?.lifecycle.state ?? 'RUNNING')}`
    : (LIVE_REASON_LABELS[link.liveReason ?? ''] ?? '连接中');

  return (
    <header className="qp-topbar" data-testid="topbar">
      <button
        type="button"
        className="qp-drawer-btn"
        aria-label="打开导航"
        aria-haspopup="dialog"
        onClick={onOpenDrawer}
      >
        <UiIcon icon={PanelLeftOpen} size={16} />
      </button>

      <Link to="/" className="qp-brand-link">
        <span className="qp-boot-seal" aria-hidden="true">
          QP
        </span>
        <span className="qp-brand-word">量化执行台</span>
        <span className="qp-brand-sub">
          {env} · {group}
        </span>
      </Link>

      <div className="qp-route-title" ref={titleSlotRef} data-testid="route-title" />

      <div className="qp-ident-strip" title={dbId ? `db_id: ${dbId}` : undefined}>
        <span className="font-mono">db {dbTail}</span>
        <span>·</span>
        <span className="font-mono">boot {bootSeq}</span>
      </div>

      <span className="qp-topbar-spacer" />

      <div className="qp-topbar-pulse">
        <span data-testid="topbar-live" data-live={link.live ? 'true' : 'false'}>
          {link.live ? <StatusDot tone="ok" text={liveLabel} /> : <StatusPill kind="STALE" text={liveLabel} />}
        </span>
        <UnknownChip ri={ri.data} />
        {holdCount > 0 ? <StatusPill kind="MANUAL_HOLD" text={`屏障 ${holdCount}`} /> : null}
        {pauseCount > 0 ? <StatusPill kind="WARN" text={`暂停 ${pauseCount}`} /> : null}
        <FreshnessTicker />
      </div>

      <div className="qp-topbar-actions">
        <div className="qp-theme-toggle" role="group" aria-label="切换控制台主题">
          <button
            type="button"
            className="qp-theme-btn"
            aria-pressed={theme === 'warm-paper'}
            onClick={() => setTheme(applyTheme('warm-paper'))}
          >
            <UiIcon icon={SunMedium} size={14} />
            <span>暖纸</span>
          </button>
          <button
            type="button"
            className="qp-theme-btn"
            aria-pressed={theme === 'warm-charcoal'}
            onClick={() => setTheme(applyTheme('warm-charcoal'))}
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
  );
}
