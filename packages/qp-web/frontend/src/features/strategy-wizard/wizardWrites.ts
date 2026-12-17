// Wizard writes (strat-deploy / strat-switch / strat-start): the request key is frozen when the operator opens the review,
// the envelope is built with it at confirm, sent exactly once, and an UNKNOWN reply hands over to receipt recovery.

import { receiptFeed } from '@/hooks/useReceipts';
import type { LinkSnap, RealtimeEngine } from '@/lib/realtime';
import {
  buildWriteContext,
  freezeEnvelope,
  scheduleReceiptRecovery,
  submitWrite,
  type SubmitWriteResult,
  type WriteRoutePath,
} from '@/lib/writes';

export interface WizardWriteRequest {
  readonly route: WriteRoutePath;
  readonly scopeKey: string;
  readonly params: unknown;
  readonly requestKey: string;
  /** Called once, right before the POST (the draft records IN_FLIGHT with the frozen key). */
  readonly onSending?: () => void;
}

export type WizardWriteOutcome =
  | { readonly kind: 'NOT_SENT'; readonly reason: string }
  | { readonly kind: 'SENT'; readonly res: SubmitWriteResult; readonly result: Readonly<Record<string, unknown>> | null };

export async function sendWizardWrite(engine: RealtimeEngine, link: LinkSnap, req: WizardWriteRequest): Promise<WizardWriteOutcome> {
  const ctx = buildWriteContext(link.meta);
  const hello = link.hello;
  if (ctx === null || hello === null) return { kind: 'NOT_SENT', reason: '执行实例上下文不可用：未发送' };
  // The instance must still be the one the review was opened for.
  const now = engine.getLinkSnapshot();
  const nowCtx = buildWriteContext(now.meta);
  if (
    now.writesLocked ||
    now.hello === null ||
    now.hello.web_instance !== hello.web_instance ||
    now.hello.build_id !== hello.build_id ||
    nowCtx === null ||
    nowCtx.boot_seq !== ctx.boot_seq
  ) {
    return { kind: 'NOT_SENT', reason: '平台或控制台实例已变化：此确认已作废，未发送' };
  }
  let envelope;
  try {
    envelope = freezeEnvelope({ route: req.route, ctx, scopeKey: req.scopeKey, params: req.params, requestKey: req.requestKey });
  } catch {
    return { kind: 'NOT_SENT', reason: '写参数无法编码：未发送' };
  }
  req.onSending?.();
  const res = await submitWrite({
    envelope,
    instance: { web_instance: hello.web_instance, build_id: hello.build_id, boot_seq: ctx.boot_seq },
    ledger: receiptFeed.ledger,
    abortInFlightViews: () => engine.abortInFlightViews(),
  });
  receiptFeed.refresh();
  if (res.outcome === 'UNKNOWN') {
    scheduleReceiptRecovery(res.receipt, receiptFeed.ledger, { onProbe: () => receiptFeed.refresh() });
  }
  const env = res.env as Readonly<Record<string, unknown>> | null;
  const raw = env && 'result' in env ? env['result'] : null;
  const result = raw !== null && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Readonly<Record<string, unknown>>) : null;
  return { kind: 'SENT', res, result };
}
