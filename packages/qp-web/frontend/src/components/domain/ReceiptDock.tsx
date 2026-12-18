import {
  ChevronDown,
  ChevronUp,
  CircleCheck,
  CircleHelp,
  CircleX,
  History,
  LoaderCircle,
  ScrollText,
  SearchX,
  X,
} from 'lucide-react';
import { useEffect, useState } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink } from '@/hooks/useRealtime';
import {
  AUTO_RECEIPT_ATTEMPTS,
  autoProbesLeft,
  receiptFeed,
  receiptResolved,
  useReceipts,
  type ReceiptFeed,
} from '@/hooks/useReceipts';
import type { ReceiptRecord, ReceiptState } from '@/lib/writes';
import type { AuditReceiptOutcome } from '@/types/wire';

import { ScopeBadge } from './ScopeBadge';

const STATE_META: Record<ReceiptState, { icon: typeof CircleHelp; text: string; tone: string }> = {
  PENDING: { icon: LoaderCircle, text: '发送中 · 等待执行响应', tone: 'warn' },
  UNKNOWN: { icon: CircleHelp, text: 'UNKNOWN · 可能已送达/可能已生效', tone: 'unknown' },
  EXECUTED: { icon: CircleCheck, text: '已执行', tone: 'ok' },
  REJECTED: { icon: CircleX, text: '已拒绝', tone: 'danger' },
  CONFLICT: { icon: SearchX, text: '请求键冲突', tone: 'danger' },
  VOID: { icon: History, text: '已作废（控制台或执行实例已变）', tone: 'stale' },
};

const AUDIT_TEXT: Record<AuditReceiptOutcome, string> = {
  COMMITTED: '回执 COMMITTED · 已提交（首次结果）',
  NOT_FOUND: '回执 NOT_FOUND · qp-exec 尚无此请求键记录（可能未送达，也可能仍在途）：结果仍未知',
  KEY_REUSED: '回执 KEY_REUSED · 该请求键已用于另一请求（摘要不符）',
  PRIOR_BOOT: '回执 PRIOR_BOOT · 记录属于上一轮启动，仅展示',
};

export interface ReceiptDockProps {
  readonly feed?: ReceiptFeed;
  /** Override the manual audit-receipt check (defaults to `feed.check`). */
  readonly onCheck?: (receipt: ReceiptRecord) => void;
  /** Render in flow instead of fixed bottom-right (dev gallery). */
  readonly inline?: boolean;
}

/** Voids PENDING/UNKNOWN receipts once (web_instance, build_id, boot_seq) moves on. */
function ReceiptInstanceGuard({ feed }: { feed: ReceiptFeed }) {
  const link = useLink();
  const webInstance = link.hello?.web_instance ?? null;
  const buildId = link.hello?.build_id ?? null;
  const bootSeq = link.meta?.exec.connected?.boot_seq ?? null;
  useEffect(() => {
    if (webInstance === null || buildId === null || bootSeq === null) return;
    feed.voidMismatched({ web_instance: webInstance, build_id: buildId, boot_seq: bootSeq });
  }, [feed, webInstance, buildId, bootSeq]);
  return null;
}

function RecoveryLine({ r, feed, onCheck }: { r: ReceiptRecord; feed: ReceiptFeed; onCheck: (r: ReceiptRecord) => void }) {
  if (r.state !== 'UNKNOWN' || r.audit_outcome === 'PRIOR_BOOT') return null;
  const checking = feed.isChecking(r.request_key);
  const left = autoProbesLeft(r);
  const spent = r.audit_attempts ?? 0;
  if (left > 0) {
    return (
      <span className="qp-dock-note" data-testid="receipt-auto">
        {checking
          ? `正在自动查回执（第 ${spent + 1}/${AUTO_RECEIPT_ATTEMPTS} 次）…`
          : `自动查回执 ${spent}/${AUTO_RECEIPT_ATTEMPTS}（1s/3s/10s），之后转为手动；同范围同动作已阻断重发`}
      </span>
    );
  }
  return (
    <span className="flex flex-wrap items-center gap-2">
      <Button size="sm" disabled={checking} onClick={() => onCheck(r)} data-testid="receipt-check">
        {checking ? '查询中…' : '查回执'}
      </Button>
      <span className="qp-dock-note">
        {spent > 0 ? `自动查回执已用 ${spent}/${AUTO_RECEIPT_ATTEMPTS} 次；` : ''}结果未定前同范围同动作禁止重发
      </span>
    </span>
  );
}

/** Persistent write-result dock (bottom right). Results never auto-dismiss; unresolved UNKNOWN cannot be dismissed. */
export function ReceiptDock({ feed = receiptFeed, onCheck, inline = false }: ReceiptDockProps) {
  const all = useReceipts(feed);
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null);
  const items = all.slice().reverse();
  const open = items.filter((r) => r.state === 'PENDING' || (r.state === 'UNKNOWN' && !receiptResolved(r))).length;
  const unknown = items.filter((r) => r.state === 'UNKNOWN' && !receiptResolved(r)).length;
  // A voided receipt (instance changed before its outcome was known) stays listed and keeps the dock open until the
  // operator dismisses it: the original write may still have taken effect.
  const voided = items.filter((r) => r.state === 'VOID').length;
  const expanded = userExpanded ?? (inline || unknown > 0 || voided > 0);
  const check = onCheck ?? ((r: ReceiptRecord) => void feed.check(r));
  const settled = items.some(receiptResolved);

  return (
    <>
      {inline ? null : <ReceiptInstanceGuard feed={feed} />}
      {items.length === 0 ? null : (
        <aside
          className="qp-dock"
          aria-label="写操作回执"
          data-testid="receipt-dock"
          data-unknown={unknown > 0 ? 'true' : undefined}
          data-inline={inline ? 'true' : undefined}
        >
          {unknown > 0 ? (
            <span className="sr-only" role="alert">
              {`有 ${unknown} 条写操作结果未知：可能已送达或已生效，请查回执`}
            </span>
          ) : null}
          {voided > 0 ? (
            <span className="sr-only" role="status" data-testid="receipt-void-status">
              {`有 ${voided} 条回执已作废：控制台或执行实例已变化，原写操作结果无法再核实，请核对当前状态`}
            </span>
          ) : null}
          <button
            type="button"
            className="qp-dock-bar"
            aria-expanded={expanded}
            onClick={() => setUserExpanded(!expanded)}
          >
            <UiIcon icon={ScrollText} size={16} />
            <span>回执 {items.length}</span>
            {open > 0 ? <span className="qp-dock-open">未决 {open}</span> : null}
            {voided > 0 ? (
              <span className="qp-dock-open" data-tone="stale" data-testid="receipt-void-count">
                作废 {voided}
              </span>
            ) : null}
            <UiIcon icon={expanded ? ChevronDown : ChevronUp} size={16} />
          </button>
          {expanded ? (
            <div className="qp-dock-panel">
              <ul className="qp-dock-list">
                {items.map((r) => {
                  const m = STATE_META[r.state];
                  const resolved = receiptResolved(r);
                  return (
                    <li
                      key={r.request_key}
                      className="qp-dock-row"
                      data-state={r.state}
                      data-audit={r.audit_outcome ?? undefined}
                      data-testid="receipt-row"
                    >
                      <div className="qp-dock-row-head">
                        <span className="font-mono font-semibold">{r.action}</span>
                        <ScopeBadge scopeKey={r.scope_key} />
                        {resolved ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="ml-auto"
                            aria-label={`移除回执 ${r.request_key}`}
                            onClick={() => feed.dismiss(r.request_key)}
                          >
                            <UiIcon icon={X} size={14} />
                          </Button>
                        ) : null}
                      </div>
                      <span className="qp-dock-state" data-tone={m.tone}>
                        <UiIcon icon={m.icon} size={14} />
                        <span>{m.text}</span>
                        {r.code ? <code>{r.code}</code> : null}
                      </span>
                      {r.audit_outcome ? (
                        <span className="qp-dock-note" data-testid="receipt-audit">
                          {AUDIT_TEXT[r.audit_outcome]}
                        </span>
                      ) : null}
                      {r.note && (!r.audit_outcome || r.audit_outcome === 'NOT_FOUND') ? (
                        <span className="qp-dock-note">{r.note}</span>
                      ) : null}
                      {r.state === 'VOID' ? (
                        <span className="qp-dock-note" data-testid="receipt-void-note">
                          结果未核实前实例已变化，此回执无法再查询；原写操作可能已生效，请在对应页面核对当前状态后再决定是否重新操作
                        </span>
                      ) : null}
                      <code className="qp-dock-key">{r.request_key}</code>
                      <RecoveryLine r={r} feed={feed} onCheck={check} />
                    </li>
                  );
                })}
              </ul>
              {settled ? (
                <div className="qp-dock-foot">
                  <Button size="sm" variant="ghost" onClick={() => feed.clearSettled()}>
                    清除已决
                  </Button>
                </div>
              ) : null}
            </div>
          ) : null}
        </aside>
      )}
    </>
  );
}
