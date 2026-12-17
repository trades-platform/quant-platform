import { ChevronRight, OctagonAlert } from 'lucide-react';
import { Link } from 'react-router';

import { UiIcon } from '@/components/ui/UiIcon';

/** Global MANUAL_HOLD / active-pause banner. Always rendered outside StaleBoundary so STALE never greys it out. */
export function ManualHoldBanner({ holds, pauses, to = '/control' }: { holds: number; pauses: number; to?: string }) {
  if (holds <= 0 && pauses <= 0) return null;
  return (
    <div className="qp-hold-banner" role="status" data-testid="manual-hold-banner">
      <div className="qp-hold-banner-body">
        <UiIcon icon={OctagonAlert} size={18} />
        <span>
          MANUAL_HOLD {holds} · 生效暂停 {pauses} · 相关账户新单门受控，屏障关闭需主机 CLI 核验
        </span>
      </div>
      <Link to={to} className="qp-btn" data-size="sm">
        <span>前往运维</span>
        <UiIcon icon={ChevronRight} size={14} />
      </Link>
    </div>
  );
}
