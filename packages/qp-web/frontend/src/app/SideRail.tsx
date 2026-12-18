import {
  Landmark,
  LayoutDashboard,
  ListOrdered,
  ListTodo,
  PanelLeftClose,
  ServerCog,
  ShieldCheck,
  SlidersHorizontal,
  Workflow,
  type LucideIcon,
} from 'lucide-react';
import { useEffect, useRef } from 'react';
import { Link, useLocation } from 'react-router';

import { Dialog } from '@/components/ui/Dialog';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { sectionOf, matchRoute, type NavSection } from '@/lib/domain';
import type { OperationsData } from '@/types/wire';

export const NAV_ITEMS: readonly { section: NavSection; to: string; label: string; icon: LucideIcon }[] = [
  { section: 'overview', to: '/', label: '运行总览', icon: LayoutDashboard },
  { section: 'strategies', to: '/strategies', label: '策略与代次', icon: Workflow },
  { section: 'orders', to: '/orders', label: '委托与队列', icon: ListOrdered },
  { section: 'accounts', to: '/accounts', label: '账户与门控', icon: Landmark },
  { section: 'modules', to: '/modules', label: '内部模块', icon: ServerCog },
  { section: 'control', to: '/control', label: '运维控制', icon: ShieldCheck },
  { section: 'settings', to: '/settings', label: '平台配置', icon: SlidersHorizontal },
];

export function NavList({ onNavigate }: { onNavigate?: () => void }) {
  const loc = useLocation();
  const current = sectionOf(matchRoute(loc.pathname).name);
  return (
    <nav aria-label="控制台主导航">
      <ul className="qp-nav-list">
        {NAV_ITEMS.map((item) => {
          const active = item.section === current;
          return (
            <li key={item.to}>
              <Link
                to={item.to}
                className="qp-nav-item"
                aria-current={active ? 'page' : undefined}
                aria-label={item.label}
                title={item.label}
                onClick={onNavigate}
              >
                <UiIcon icon={item.icon} size={16} />
                <span className="qp-nav-label">{item.label}</span>
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

function RailFoot() {
  const ops = useView<OperationsData>('operations?active_only=true');
  const activeOps = ops.data?.items ?? [];
  return (
    <div className="qp-rail-foot">
      <div className="flex items-center gap-1.5">
        <UiIcon icon={ListTodo} size={14} />
        <span>长动作：{activeOps.length} 进行中</span>
      </div>
      <div className="mt-1 font-mono">127.0.0.1 · 环回入口</div>
      {import.meta.env.DEV ? (
        <div className="qp-rail-dev">
          <Link to="/__dev/ui">/__dev/ui</Link>
          <Link to="/__dev/states">/__dev/states</Link>
        </div>
      ) : null}
    </div>
  );
}

/** ≥768px: sticky rail (208px, icon-only 56px below 1280px). */
export function SideRail() {
  return (
    <aside className="qp-rail" aria-label="侧轨">
      <NavList />
      <RailFoot />
    </aside>
  );
}

/** <768px: the same navigation in a native <dialog> drawer; closes on navigation. */
export function NavDrawer({ open, onClose }: { open: boolean; onClose: () => void }) {
  const loc = useLocation();
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });
  useEffect(() => {
    onCloseRef.current();
  }, [loc.pathname]);
  return (
    <Dialog
      open={open}
      onClose={() => onClose()}
      variant="sheet-left"
      title="导航"
      titleIcon={<UiIcon icon={PanelLeftClose} size={16} />}
      testId="nav-drawer"
    >
      <NavList onNavigate={onClose} />
      <RailFoot />
    </Dialog>
  );
}
