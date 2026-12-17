import { useEffect, useState, type ReactNode } from 'react';
import { useLocation } from 'react-router';

import { ConfirmWrite } from '@/components/domain/ConfirmWrite';
import { OFFLINE_EXEC_STATES } from '@/components/domain/ViewFrame';
import { ReceiptDock } from '@/components/domain/ReceiptDock';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { useLink, useView } from '@/hooks/useRealtime';
import type { BarriersData, RiskAndQueuesData } from '@/types/wire';

import { ConnectionRibbon } from './ConnectionRibbon';
import { ErrorBoundary } from './ErrorBoundary';
import { NavDrawer, SideRail } from './SideRail';
import { SkipLink } from './SkipLink';
import { TopBar } from './TopBar';

/** Global state markers on <html> (data-qp-hold / -offline / -locked) for tests and screenshots. */
function GlobalMarkers() {
  const link = useLink();
  const bars = useView<BarriersData>('barriers');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const hold =
    (bars.data?.barriers.some((b) => b.state === 'MANUAL_HOLD') ?? false) ||
    (rq.data?.pauses.some((p) => p.state === 'ACTIVE') ?? false);
  const execState = link.meta?.exec.state ?? null;
  const offline = execState !== null && OFFLINE_EXEC_STATES.has(execState);
  useEffect(() => {
    const ds = document.documentElement.dataset;
    ds['qpHold'] = hold ? '1' : '0';
    ds['qpOffline'] = offline ? '1' : '0';
    ds['qpLocked'] = link.writesLocked ? '1' : '0';
  }, [hold, offline, link.writesLocked]);
  return null;
}

function StartPlatformConfirm({ open, onClose }: { open: boolean; onClose: () => void }) {
  return (
    <ConfirmWrite
      open={open}
      tier="B"
      title="启动平台（qp-exec）"
      scopeKey="GLOBAL"
      summary="将按当前配置启动执行根；启动后各策略仍需按上次运行清单逐个恢复。"
      confirmLabel="确认启动"
      disabledReason="网页写链路尚未接入：请暂时使用本机 CLI 启动平台"
      onConfirm={onClose}
      onCancel={onClose}
      testId="start-platform-confirm"
    />
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const loc = useLocation();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [startOpen, setStartOpen] = useState(false);

  return (
    <TooltipProvider delayDuration={300}>
      <div className="qp-shell">
        <SkipLink />
        <GlobalMarkers />
        <TopBar onOpenDrawer={() => setDrawerOpen(true)} />
        <SideRail />
        <NavDrawer open={drawerOpen} onClose={() => setDrawerOpen(false)} />
        <ConnectionRibbon onStart={() => setStartOpen(true)} />
        <div className="qp-main-wrap">
          <main id="content" tabIndex={-1} className="qp-main">
            <ErrorBoundary resetKey={loc.pathname}>{children}</ErrorBoundary>
          </main>
        </div>
        <ReceiptDock />
        <StartPlatformConfirm open={startOpen} onClose={() => setStartOpen(false)} />
      </div>
    </TooltipProvider>
  );
}
