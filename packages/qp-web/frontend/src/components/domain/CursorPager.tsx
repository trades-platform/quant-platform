import { ArrowLeft, ArrowRight } from 'lucide-react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import type { UsStr } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';

export interface CursorPagerProps {
  readonly onBefore: (() => void) | null;
  readonly onAfter: (() => void) | null;
  readonly sampleUs?: UsStr | string | null;
  readonly busy?: boolean;
}

/** Cursor pages are point-in-time snapshots: no page totals and never labelled live. */
export function CursorPager({ onBefore, onAfter, sampleUs = null, busy = false }: CursorPagerProps) {
  return (
    <nav className="qp-pager" aria-label="分页（游标）">
      <span className="qp-pager-note">时点快照 · {fmtTsUs(sampleUs)}</span>
      <Button size="sm" disabled={!onBefore || busy} onClick={() => onBefore?.()}>
        <UiIcon icon={ArrowLeft} size={14} />
        <span>更早</span>
      </Button>
      <Button size="sm" disabled={!onAfter || busy} onClick={() => onAfter?.()}>
        <span>更新</span>
        <UiIcon icon={ArrowRight} size={14} />
      </Button>
    </nav>
  );
}
