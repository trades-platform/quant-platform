// Write submission for the strategy detail page: the request key is generated when the operator opens the review,
// the envelope is frozen at confirm with that key, sent exactly once, and an UNKNOWN reply starts receipt recovery.

import type { RealtimeEngine, LinkSnap } from '@/lib/realtime';
import { receiptFeed } from '@/hooks/useReceipts';
import {
  buildWriteContext,
  errorText,
  freezeEnvelope,
  scheduleReceiptRecovery,
  submitWrite,
  type WriteOutcome,
  type WriteRoutePath,
} from '@/lib/writes';

export interface StrategyWriteRequest<P> {
  readonly route: WriteRoutePath;
  readonly scopeKey: string;
  readonly params: P;
  readonly requestKey: string;
}

export interface StrategyWriteResult {
  readonly route: WriteRoutePath;
  readonly title: string;
  readonly outcome: WriteOutcome | 'NOT_SENT';
  readonly code: string | null;
  readonly operationId: string | null;
  readonly requestKey: string;
}

export async function sendStrategyWrite<P>(
  engine: RealtimeEngine,
  link: LinkSnap,
  title: string,
  req: StrategyWriteRequest<P>,
): Promise<StrategyWriteResult> {
  const ctx = buildWriteContext(link.meta);
  if (ctx === null || link.hello === null) {
    return { route: req.route, title, outcome: 'NOT_SENT', code: 'E_NO_CONTEXT', operationId: null, requestKey: req.requestKey };
  }
  const envelope = freezeEnvelope<P>({
    route: req.route,
    ctx,
    scopeKey: req.scopeKey,
    params: req.params,
    requestKey: req.requestKey,
  });
  const res = await submitWrite({
    envelope,
    instance: { web_instance: link.hello.web_instance, build_id: link.hello.build_id, boot_seq: ctx.boot_seq },
    ledger: receiptFeed.ledger,
    abortInFlightViews: () => engine.abortInFlightViews(),
  });
  receiptFeed.refresh();
  if (res.outcome === 'UNKNOWN') {
    scheduleReceiptRecovery(res.receipt, receiptFeed.ledger, { onProbe: () => receiptFeed.refresh() });
  }
  const result = res.env && 'result' in res.env ? (res.env.result as { operation_id?: unknown } | null) : null;
  return {
    route: req.route,
    title,
    outcome: res.outcome,
    code: res.receipt.code ?? null,
    operationId: result && typeof result.operation_id === 'string' ? result.operation_id : null,
    requestKey: req.requestKey,
  };
}

/** Persistent inline result text (never a toast): UNKNOWN is never shown as success or failure. */
export function resultText(r: StrategyWriteResult): string {
  switch (r.outcome) {
    case 'EXECUTED':
      return r.operationId ? `${r.title} · 已受理 · 长动作 ${r.operationId}（进度见运行区）` : `${r.title} · 已执行`;
    case 'REJECTED':
      return `${r.title} · 被拒绝 · ${r.code ?? 'REJECTED'} · ${errorText(r.code)}`;
    case 'UNKNOWN':
      return `${r.title} · 结果未知（可能已送达/可能已生效）· 请在回执坞查回执；同范围同动作已阻断`;
    default:
      return `${r.title} · 未发送 · 执行实例上下文缺失，请刷新后重试`;
  }
}
