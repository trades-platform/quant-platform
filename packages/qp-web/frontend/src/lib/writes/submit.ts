// Write submission pipeline and automatic 1s / 3s / 10s UNKNOWN receipt recovery (§4.7).

import { postJson, type FetchLike } from '@/lib/api';
import { confirmCheck, type ConfirmCheckInput, type ConfirmCheckInstance } from '@/lib/domain/preview';
import type { UsStr } from '@/lib/num';
import type {
  ApiEnvelope,
  AuditReceiptResponse,
  MetaDoc,
  PreviewPause,
  ResumePreviewData,
  ViewMeta,
  WriteContext,
} from '@/types/wire';
import { classify, receiptOutcome, type ReceiptInterpretation, type WriteOutcome } from './classify';
import {
  RECEIPT_POLL_DELAYS_MS,
  type InstanceTriplet,
  type ReceiptLedger,
  type ReceiptRecord,
} from './receipts';
import { consumeEnvelope, sha256Hex, type FrozenEnvelope } from './requestKey';

/** Build WriteContext strictly from meta.exec.connected. */
export function buildWriteContext(meta: MetaDoc | null): WriteContext | null {
  const c = meta?.exec.connected;
  if (!c) return null;
  return Object.freeze({
    env: c.env,
    execution_group: c.execution_group,
    db_id: c.db_id,
    boot_seq: c.boot_seq,
  });
}

export interface SubmitWriteOptions<P> {
  readonly envelope: FrozenEnvelope<P>;
  readonly instance: InstanceTriplet;
  readonly ledger: ReceiptLedger;
  readonly abortInFlightViews: () => void;
  readonly fetchImpl?: FetchLike | undefined;
  readonly signal?: AbortSignal | undefined;
}

export interface SubmitWriteResult {
  readonly outcome: WriteOutcome;
  readonly http: number | null;
  readonly env: ApiEnvelope | null;
  readonly receipt: ReceiptRecord;
}

/**
 * Execute a frozen write envelope:
 *   1. Abort in-flight view GETs (ARCH-FINAL §5.7)
 *   2. Consume envelope (single-use)
 *   3. Persist PENDING receipt with SHA-256 body digest to sessionStorage
 *   4. POST /api/actions/<route> (never retries)
 *   5. Classify outcome and update receipt
 */
export async function submitWrite<P>(opts: SubmitWriteOptions<P>): Promise<SubmitWriteResult> {
  const { envelope, instance, ledger, abortInFlightViews, fetchImpl = fetch, signal } = opts;

  abortInFlightViews();
  const body = consumeEnvelope(envelope);
  const bodyDigest = await sha256Hex(envelope.bodyJson);

  const pending: ReceiptRecord = {
    request_key: body.request_key,
    route: envelope.route,
    action: envelope.action,
    scope_key: body.scope_key,
    state: 'PENDING',
    web_instance: instance.web_instance,
    build_id: instance.build_id,
    boot_seq: instance.boot_seq,
    body_sha256: bodyDigest,
    body: body as ReceiptRecord['body'],
    code: null,
    note: null,
  };
  ledger.add(pending);

  const reply = await postJson(`/api/actions/${envelope.route}`, body, signal, fetchImpl);
  const outcome = classify(reply.http, reply.env);
  const code =
    reply.env && 'code' in reply.env && typeof reply.env.code === 'string' ? reply.env.code : null;

  const updated =
    ledger.update(body.request_key, {
      state: outcome,
      code,
    }) ?? { ...pending, state: outcome, code };

  return {
    outcome,
    http: reply.http,
    env: reply.env,
    receipt: updated,
  };
}

/** Single read-only audit-receipt check against POST /api/actions/audit-receipt. */
export async function checkAuditReceipt(
  receipt: ReceiptRecord,
  ledger: ReceiptLedger,
  fetchImpl: FetchLike = fetch,
): Promise<ReceiptInterpretation> {
  if (!receipt.route || !receipt.body) {
    return { state: 'UNKNOWN', note: '本地回执缺少原始请求体，无法校验摘要', done: true };
  }
  const payload = {
    route: receipt.route,
    ctx: receipt.body.ctx,
    request_key: receipt.body.request_key,
    scope_key: receipt.body.scope_key,
    params: receipt.body.params,
  };
  const reply = await postJson('/api/actions/audit-receipt', payload, undefined, fetchImpl);
  const interp = receiptOutcome(reply.http, reply.env as AuditReceiptResponse | null);
  ledger.update(receipt.request_key, {
    state: interp.state,
    note: interp.note,
    ...(interp.outcome !== undefined ? { audit_outcome: interp.outcome } : {}),
  });
  return interp;
}

export interface RecoveryHandle {
  readonly cancel: () => void;
}

/**
 * Automatic 1s / 3s / 10s audit-receipt recovery for an UNKNOWN receipt (§4.7).
 * Stops early once `done === true` or cancelled; after 3 attempts operator switches to manual check.
 */
export function scheduleReceiptRecovery(
  receipt: ReceiptRecord,
  ledger: ReceiptLedger,
  opts: {
    readonly fetchImpl?: FetchLike | undefined;
    readonly onProbe?: ((attempt: number, interp: ReceiptInterpretation) => void) | undefined;
    readonly setTimeoutImpl?: ((fn: () => void, ms: number) => ReturnType<typeof setTimeout>) | undefined;
    readonly clearTimeoutImpl?: ((id: ReturnType<typeof setTimeout>) => void) | undefined;
  } = {},
): RecoveryHandle {
  const fetchImpl = opts.fetchImpl ?? fetch;
  const setTimer = opts.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const clearTimer = opts.clearTimeoutImpl ?? ((id: ReturnType<typeof setTimeout>) => clearTimeout(id));

  let cancelled = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let idx = 0;

  const scheduleNext = (): void => {
    if (cancelled || idx >= RECEIPT_POLL_DELAYS_MS.length) return;
    const delay = RECEIPT_POLL_DELAYS_MS[idx] ?? 10_000;
    const attempt = idx + 1;
    idx += 1;
    timer = setTimer(() => {
      timer = null;
      if (cancelled) return;
      void checkAuditReceipt(receipt, ledger, fetchImpl).then((interp) => {
        if (cancelled) return;
        opts.onProbe?.(attempt, interp);
        if (!interp.done) {
          scheduleNext();
        }
      });
    }, delay);
  };

  scheduleNext();

  return {
    cancel: () => {
      cancelled = true;
      if (timer !== null) {
        clearTimer(timer);
        timer = null;
      }
    },
  };
}

export interface ResumeSecondLockInput {
  /** The four pause fields the operator reviewed (pause_id, kind, scope_key, pause_ver). */
  readonly pause: PreviewPause;
  /** Canonical `resume_preview?pause_id&pause_ver` view key. */
  readonly previewKey: string;
  /** evidence_digest pinned when the operator reviewed the preview. */
  readonly pinnedDigest: string;
  /** The subscribed snapshot shown at the moment of the click. */
  readonly shown: { readonly meta: ViewMeta | null; readonly data: ResumePreviewData | null | undefined };
  /** engine.refetch (fence+1 on the preview key). */
  readonly refetch: (keys: readonly string[]) => void;
  /** Instance triple read after the fresh preview returns. */
  readonly instanceNow: () => ConfirmCheckInstance | null;
  readonly ctxNow: () => Pick<WriteContext, 'boot_seq'> | null;
  readonly webNowUs: () => UsStr | null;
  readonly fetchImpl?: FetchLike | undefined;
}

/**
 * Second lock of the resume-manual double lock (§4.7): fence+1 on the preview key, then a cache-bypassing
 * `POST /api/actions/resume-preview {pause_id, pause_ver, expect_digest}`. Returns null only when
 * digest_ok && match && !meta.stale && view.complete && the four pause fields match && the instance triple is
 * unchanged && webNow < the earliest may_trade deadline; otherwise the blocking reason (nothing is sent).
 */
export async function resumeSecondLock(input: ResumeSecondLockInput): Promise<string | null> {
  const { pause, previewKey, pinnedDigest, shown } = input;
  if (!shown.meta || !shown.data || shown.data.evidence_digest !== pinnedDigest) {
    return '预览已变化：请重新审阅';
  }
  input.refetch([previewKey]);
  const reply = await postJson(
    '/api/actions/resume-preview',
    { pause_id: pause.pause_id, pause_ver: pause.pause_ver, expect_digest: pinnedDigest },
    undefined,
    input.fetchImpl ?? fetch,
  );
  const body = reply.env as ConfirmCheckInput['body'];
  if (reply.http === 200 && body && body.match !== true) return '预览已变化：请重新审阅';
  return confirmCheck({
    status: reply.http,
    body,
    shown,
    pause,
    webNowUs: input.webNowUs(),
    instance: input.instanceNow(),
    ctx: input.ctxNow(),
  });
}
