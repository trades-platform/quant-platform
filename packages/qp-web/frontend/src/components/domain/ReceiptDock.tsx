import { ChevronDown, ChevronUp, CircleCheck, CircleHelp, CircleX, History, LoaderCircle, ScrollText, SearchX } from 'lucide-react';
import { useState } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { receiptFeed, useReceipts, type ReceiptFeed } from '@/hooks/useReceipts';
import type { ReceiptRecord, ReceiptState } from '@/lib/writes';

import { ScopeBadge } from './ScopeBadge';

const STATE_META: Record<ReceiptState, { icon: typeof CircleHelp; text: string; tone: string }> = {
  PENDING: { icon: LoaderCircle, text: '发送中 · 等待执行响应', tone: 'warn' },
  UNKNOWN: { icon: CircleHelp, text: 'UNKNOWN · 可能已送达/可能已生效', tone: 'unknown' },
  EXECUTED: { icon: CircleCheck, text: '已执行', tone: 'ok' },
  REJECTED: { icon: CircleX, text: '已拒绝', tone: 'danger' },
  CONFLICT: { icon: SearchX, text: '请求键冲突', tone: 'danger' },
  VOID: { icon: History, text: '已作废（实例已变）', tone: 'stale' },
};

export interface ReceiptDockProps {
  readonly feed?: ReceiptFeed;
  /** Manual audit-receipt lookup for an UNKNOWN; absent until the write chain is wired. */
  readonly onCheck?: (receipt: ReceiptRecord) => void;
  /** Render in flow instead of fixed bottom-right (dev gallery). */
  readonly inline?: boolean;
}

/** Persistent write-result dock (bottom right). Results never auto-dismiss; UNKNOWN stays until resolved. */
export function ReceiptDock({ feed = receiptFeed, onCheck, inline = false }: ReceiptDockProps) {
  const all = useReceipts(feed);
  const [expanded, setExpanded] = useState(inline);
  const items = all.filter((r) => r.state !== 'VOID').slice().reverse();
  if (items.length === 0) return null;
  const open = items.filter((r) => r.state === 'UNKNOWN' || r.state === 'PENDING').length;
  const unknown = items.filter((r) => r.state === 'UNKNOWN').length;

  return (
    <aside
      className="qp-dock"
      aria-label="写操作回执"
      data-unknown={unknown > 0 ? 'true' : undefined}
      data-inline={inline ? 'true' : undefined}
    >
      {unknown > 0 ? (
        <span className="sr-only" role="alert">
          {`有 ${unknown} 条写操作结果未知：可能已送达或已生效，请查回执`}
        </span>
      ) : null}
      <button
        type="button"
        className="qp-dock-bar"
        aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
      >
        <UiIcon icon={ScrollText} size={16} />
        <span>回执 {items.length}</span>
        {open > 0 ? <span className="qp-dock-open">未决 {open}</span> : null}
        <UiIcon icon={expanded ? ChevronDown : ChevronUp} size={16} />
      </button>
      {expanded ? (
        <div className="qp-dock-panel">
          <ul className="qp-dock-list">
            {items.map((r) => {
              const m = STATE_META[r.state];
              return (
                <li key={r.request_key} className="qp-dock-row" data-state={r.state}>
                  <div className="qp-dock-row-head">
                    <span className="font-mono font-semibold">{r.action}</span>
                    <ScopeBadge scopeKey={r.scope_key} />
                  </div>
                  <span className="qp-dock-state" data-tone={m.tone}>
                    <UiIcon icon={m.icon} size={14} />
                    <span>{m.text}</span>
                    {r.code ? <code>{r.code}</code> : null}
                  </span>
                  <code className="qp-dock-key">{r.request_key}</code>
                  {r.state === 'UNKNOWN' ? (
                    onCheck ? (
                      <Button size="sm" onClick={() => onCheck(r)}>
                        查回执
                      </Button>
                    ) : (
                      <span className="qp-dock-note">自动查回执 1s/3s/10s 后转为手动；同范围同动作已阻断</span>
                    )
                  ) : null}
                </li>
              );
            })}
          </ul>
          <div className="qp-dock-foot">
            <Button size="sm" variant="ghost" onClick={() => feed.clearSettled()}>
              清除已决
            </Button>
          </div>
        </div>
      ) : null}
    </aside>
  );
}
