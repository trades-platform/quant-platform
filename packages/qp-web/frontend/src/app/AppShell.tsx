import { useEffect, useState, type ReactNode } from 'react';
import { useLocation } from 'react-router';

import { OFFLINE_EXEC_STATES } from '@/components/domain/ViewFrame';
import { ReceiptDock } from '@/components/domain/ReceiptDock';
import { RouteTitleSlot } from '@/components/domain/routeTitle';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { useLink, useView } from '@/hooks/useRealtime';
import type { BarriersData, RiskAndQueuesData } from '@/types/wire';

import { ConnectionRibbon } from './ConnectionRibbon';
import { ErrorBoundary } from './ErrorBoundary';
import { FatalHostScreen } from './FatalHostScreen';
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

export function AppShell({ children }: { children: ReactNode }) {
  const loc = useLocation();
  const link = useLink();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [titleSlot, setTitleSlot] = useState<HTMLElement | null>(null);

  if (link.fatalHostError !== null) {
    return <FatalHostScreen message={link.fatalHostError} />;
  }

  return (
    <TooltipProvider delayDuration={300}>
      <div className="qp-shell">
        <SkipLink />
        <GlobalMarkers />
        <TopBar onOpenDrawer={() => setDrawerOpen(true)} titleSlotRef={setTitleSlot} />
        <SideRail />
        <NavDrawer open={drawerOpen} onClose={() => setDrawerOpen(false)} />
        <ConnectionRibbon />
        <div className="qp-main-wrap">
          <main id="content" tabIndex={-1} className="qp-main">
            <RouteTitleSlot.Provider value={titleSlot}>
              <ErrorBoundary resetKey={loc.pathname}>{children}</ErrorBoundary>
            </RouteTitleSlot.Provider>
          </main>
        </div>
        <ReceiptDock />
      </div>
    </TooltipProvider>
  );
}
