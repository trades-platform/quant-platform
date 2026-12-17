import { CircleCheck, CircleHelp, CircleX, DoorOpen, LoaderCircle, ShieldAlert, TriangleAlert } from 'lucide-react';
import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';

import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { Input } from '@/components/ui/Input';
import { UiIcon } from '@/components/ui/UiIcon';
import { receiptFeed, useReceipts, type ReceiptFeed } from '@/hooks/useReceipts';
import { useEngine, useLink, useView } from '@/hooks/useRealtime';
import { wireJson } from '@/lib/json';
import type { ViewSlot } from '@/lib/realtime';
import {
  buildWriteContext,
  errorText,
  evaluateWriteGate,
  freezeEnvelope,
  submitWrite,
  type FrozenEnvelope,
  type GatedAction,
  type SubmitWriteResult,
  type WriteRoutePath,
} from '@/lib/writes';
import type { RuntimeInfoData } from '@/types/wire';

import { ScopeBadge } from './ScopeBadge';

/** qp ShortStr: 1–64 printable ASCII, no leading/trailing space. */
export const SHORT_STR = /^[!-~](?:[ -~]{0,62}[!-~])?$/;

export type ConfirmTier = 'A' | 'B' | 'C';

export type ConfirmResultKind = 'EXECUTED' | 'REJECTED' | 'UNKNOWN' | 'INFO';

/** Outcome panel shown in place of the form once the request has been answered. */
export interface ConfirmResult {
  readonly kind: ConfirmResultKind;
  readonly title: string;
  readonly detail?: ReactNode;
  readonly code?: string | null;
  readonly requestKey?: string | null;
}

/** Wires the dialog to the §4.6 gate and the §4.7 submission discipline. */
export interface ConfirmWriteSpec {
  readonly route: WriteRoutePath;
  /** Gate / receipt action name; defaults to the route. */
  readonly action?: GatedAction | undefined;
  /** Params for the frozen envelope; a different wire encoding invalidates the request_key. */
  readonly params: (reason: string | null) => unknown;
  readonly requiredViews?: readonly string[] | undefined;
  readonly views?: Readonly<Record<string, ViewSlot | undefined>> | undefined;
  readonly cancelOpen?: boolean | undefined;
  /** Runs after the click and before the POST; a returned reason aborts without sending anything. */
  readonly preflight?: (() => Promise<string | null>) | undefined;
  /** Progress text while `preflight` runs. */
  readonly preflightText?: string | undefined;
  readonly onSettled?: ((result: SubmitWriteResult) => void) | undefined;
  readonly feed?: ReceiptFeed | undefined;
}

export interface ConfirmWriteProps {
  readonly open: boolean;
  /** A = opens a door, B = global/lifecycle, C = narrow close-the-door (pause/freeze). */
  readonly tier: ConfirmTier;
  /** Verb + object, e.g. "解除 MANUAL 暂停 p-17". */
  readonly title: string;
  readonly scopeKey: string;
  /** Impact summary (aria-describedby of the dialog). */
  readonly summary: ReactNode;
  readonly children?: ReactNode;
  readonly confirmLabel: string;
  /** Defaults to true for tiers A and B. */
  readonly reasonRequired?: boolean;
  readonly reasonPresets?: readonly string[];
  /** Tier A only: the risk acknowledgement the operator must tick. */
  readonly riskAckText?: ReactNode;
  /** Gate/precondition failure; confirm stays disabled and the reason is shown. */
  readonly disabledReason?: string | null;
  readonly inFlight?: boolean;
  /** In-flight progress line (defaults to a generic "waiting for the execution answer"). */
  readonly progress?: ReactNode;
  /** Extra alert above the form (e.g. "re-confirm required"). */
  readonly notice?: ReactNode;
  /** Once set the form is replaced by the outcome and the footer offers only 「关闭」. */
  readonly result?: ConfirmResult | null;
  /** The frozen request key of the envelope under review. */
  readonly requestKey?: string | null;
  /** Controlled reason (optional). */
  readonly reason?: string;
  readonly onReasonChange?: (reason: string) => void;
  readonly onConfirm?: (input: { readonly reason: string | null }) => void;
  readonly onCancel: () => void;
  /** Close after a result (defaults to onCancel). */
  readonly onDone?: () => void;
  /** When set the dialog runs the real write pipeline itself (gate → freeze → submit → classify). */
  readonly write?: ConfirmWriteSpec;
  readonly testId?: string;
}

const TIER_ICON = { A: DoorOpen, B: ShieldAlert, C: TriangleAlert } as const;

const RESULT_META: Record<ConfirmResultKind, { icon: typeof CircleCheck; cls: string }> = {
  EXECUTED: { icon: CircleCheck, cls: 'border-[var(--ok)] bg-[var(--ok-bg)] text-[var(--ok)]' },
  REJECTED: { icon: CircleX, cls: 'border-[var(--danger)] bg-[var(--danger-bg)] text-[var(--danger)]' },
  UNKNOWN: { icon: CircleHelp, cls: 'border-[var(--danger)] bg-[var(--danger-bg)] text-[var(--danger)]' },
  INFO: { icon: TriangleAlert, cls: 'border-[var(--warn)] bg-[var(--warn-bg)] text-[var(--warn)]' },
};

/**
 * Three-tier write confirmation (native <dialog>). Initial focus is always on 「取消」, Enter never confirms,
 * tier A additionally needs a ticked risk acknowledgement and carries a 3px danger strip and an 「开门」 badge.
 * With `write` the dialog owns the whole §4.7 pipeline; without it the owner handles `onConfirm`.
 */
export function ConfirmWrite(props: ConfirmWriteProps) {
  if (!props.open) return null;
  if (props.write) return <ConfirmWriteWired {...props} write={props.write} />;
  return <ConfirmWriteBody {...props} />;
}

/** Map a submission into the outcome panel. */
export function writeResultPanel(res: SubmitWriteResult): ConfirmResult {
  const code = res.receipt.code ?? null;
  const requestKey = res.receipt.request_key;
  if (res.outcome === 'EXECUTED') {
    return { kind: 'EXECUTED', title: '已执行', detail: 'qp-exec 已确认执行此请求。', code, requestKey };
  }
  if (res.outcome === 'REJECTED') {
    return { kind: 'REJECTED', title: '已拒绝 · 未做任何修改', detail: errorText(code), code, requestKey };
  }
  return {
    kind: 'UNKNOWN',
    title: '结果未知 · 可能已送达/可能已生效',
    detail:
      (code ? `${errorText(code)} ` : '未收到可解析的执行应答。') +
      '不要重发同一操作：回执坞将自动查回执（1s/3s/10s），之后可手动「查回执」。',
    code,
    requestKey,
  };
}

type WritePhase = 'review' | 'verifying' | 'sending' | 'done';

function envelopeSig(route: string, action: string, scopeKey: string, ctx: unknown, params: unknown): string | null {
  try {
    return wireJson({ route, action, scopeKey, ctx, params });
  } catch {
    return null;
  }
}

function ConfirmWriteWired(props: ConfirmWriteProps & { readonly write: ConfirmWriteSpec }) {
  const { write, scopeKey, tier, onCancel, onDone } = props;
  const engine = useEngine();
  const link = useLink();
  const runtimeInfo = useView<RuntimeInfoData>('runtime_info');
  const feed = write.feed ?? receiptFeed;
  const receipts = useReceipts(feed);
  const action: GatedAction = write.action ?? write.route;
  const reasonRequired = props.reasonRequired ?? tier !== 'C';

  const [reason, setReason] = useState('');
  const [phase, setPhase] = useState<WritePhase>('review');
  const [result, setResult] = useState<ConfirmResult | null>(null);
  const [lockError, setLockError] = useState<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const ctx = buildWriteContext(link.meta);
  const params = write.params(reasonRequired ? reason : null);
  const sig = ctx === null ? null : envelopeSig(write.route, action, scopeKey, ctx, params);

  // The envelope (and its request_key) is frozen when the review opens; any change to what would be sent
  // invalidates it and mints a fresh key. Once sent it never changes again.
  const [frozen, setFrozen] = useState<{ sig: string | null; env: FrozenEnvelope<unknown> | null }>({ sig: null, env: null });
  if (phase === 'review' && frozen.sig !== sig) {
    setFrozen({
      sig,
      env:
        sig === null || ctx === null
          ? null
          : freezeEnvelope({ route: write.route, action, ctx, scopeKey, params }),
    });
    if (lockError !== null) setLockError(null);
  }
  const envelope = frozen.sig === sig ? frozen.env : null;

  const blocking =
    receipts.find((r) => r.state === 'UNKNOWN' && r.action === action && r.scope_key === scopeKey && r.audit_outcome !== 'PRIOR_BOOT') ??
    null;
  const gate = evaluateWriteGate({
    action,
    scopeKey,
    link,
    runtimeInfo,
    views: write.views,
    requiredViews: write.requiredViews,
    cancelOpen: write.cancelOpen,
    blockingReceipt: blocking,
  });

  const disabledReason =
    phase !== 'review'
      ? null
      : (gate.reason ??
        props.disabledReason ??
        (ctx === null ? '执行实例上下文不可用' : envelope === null ? '写参数无法编码，未发送' : null));

  const run = async () => {
    const env = envelope;
    const hello = link.hello;
    if (env === null || env.sent || hello === null) return;
    setLockError(null);
    if (write.preflight) {
      setPhase('verifying');
      let why: string | null;
      try {
        why = await write.preflight();
      } catch {
        why = '复验失败：未取得新鲜预览';
      }
      if (!mounted.current) return;
      if (why !== null) {
        setLockError(why);
        setPhase('review');
        return;
      }
    }
    // The instance must still be the one the envelope was frozen for.
    const now = engine.getLinkSnapshot();
    const nowCtx = buildWriteContext(now.meta);
    if (
      now.writesLocked ||
      now.hello === null ||
      now.hello.web_instance !== hello.web_instance ||
      now.hello.build_id !== hello.build_id ||
      nowCtx === null ||
      nowCtx.boot_seq !== env.body.ctx.boot_seq
    ) {
      setLockError('平台或控制台实例已变化：此确认已作废，未发送');
      setPhase('review');
      return;
    }
    setPhase('sending');
    const res = await submitWrite({
      envelope: env,
      instance: { web_instance: hello.web_instance, build_id: hello.build_id, boot_seq: env.body.ctx.boot_seq },
      ledger: feed.ledger,
      abortInFlightViews: () => engine.abortInFlightViews(),
    });
    feed.refresh();
    write.onSettled?.(res);
    if (!mounted.current) return;
    setResult(writeResultPanel(res));
    setPhase('done');
  };

  const inFlight = phase === 'verifying' || phase === 'sending';
  const lifecycleNote = phase === 'review' && gate.enabled ? gate.lifecycleNote : null;
  const notice =
    lockError !== null || lifecycleNote !== null || props.notice ? (
      <>
        {props.notice}
        {lockError !== null ? (
          <p className="qp-why" role="alert" data-testid="confirm-lock-error">
            {lockError}
          </p>
        ) : null}
        {lifecycleNote !== null ? <p className="m-0 text-xs text-[var(--fg-3)]">{lifecycleNote}</p> : null}
      </>
    ) : null;

  return (
    <ConfirmWriteBody
      {...props}
      reasonRequired={reasonRequired}
      reason={reason}
      onReasonChange={setReason}
      disabledReason={disabledReason}
      inFlight={inFlight}
      progress={
        phase === 'verifying'
          ? (write.preflightText ?? '正在复验（第二道锁）…')
          : '已发送 · 正在等待执行响应（不会自动重试）…'
      }
      notice={notice}
      result={result}
      requestKey={envelope?.body.request_key ?? null}
      onConfirm={() => void run()}
      onCancel={onCancel}
      onDone={onDone ?? onCancel}
    />
  );
}

function ResultPanel({ result }: { result: ConfirmResult }) {
  const m = RESULT_META[result.kind];
  return (
    <div
      className={`flex flex-col gap-1 rounded-[3px] border px-3 py-2 ${m.cls}`}
      role={result.kind === 'UNKNOWN' || result.kind === 'REJECTED' ? 'alert' : 'status'}
      data-testid="confirm-result"
      data-outcome={result.kind}
    >
      <span className="inline-flex items-center gap-2 text-[13px] font-semibold">
        <UiIcon icon={m.icon} size={16} />
        <span>{result.title}</span>
        {result.code ? <code className="font-mono text-xs">{result.code}</code> : null}
      </span>
      {result.detail ? <div className="text-[13px] leading-5 text-[var(--fg)]">{result.detail}</div> : null}
      {result.requestKey ? (
        <code className="break-all font-mono text-xs text-[var(--fg-3)]">{result.requestKey}</code>
      ) : null}
    </div>
  );
}

function ConfirmWriteBody({
  open,
  tier,
  title,
  scopeKey,
  summary,
  children,
  confirmLabel,
  reasonRequired = tier !== 'C',
  reasonPresets = [],
  riskAckText = '我已核对影响范围与剩余门控，确认执行此开门操作。',
  disabledReason = null,
  inFlight = false,
  progress,
  notice,
  result = null,
  requestKey = null,
  reason: controlledReason,
  onReasonChange,
  onConfirm,
  onCancel,
  onDone,
  testId,
}: ConfirmWriteProps) {
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const confirmRef = useRef<HTMLButtonElement | null>(null);
  const doneRef = useRef<HTMLButtonElement | null>(null);
  const inFlightRef = useRef(inFlight);
  const reasonId = useId();
  const whyId = useId();
  const [localReason, setLocalReason] = useState('');
  const [acked, setAcked] = useState(false);
  const reason = controlledReason ?? localReason;
  const setReason = (v: string) => {
    if (onReasonChange) onReasonChange(v);
    if (controlledReason === undefined) setLocalReason(v);
  };

  useEffect(() => {
    inFlightRef.current = inFlight;
  });

  // While IN_FLIGHT the dialog must not go away: Dialog already refuses `cancel`, and if a UA closes it anyway
  // (e.g. a repeated Esc without user activation) it is shown again.
  useEffect(() => {
    const dlg = cancelRef.current?.closest('dialog') ?? doneRef.current?.closest('dialog') ?? null;
    if (!dlg) return undefined;
    const onClose = () => {
      if (inFlightRef.current && dlg.isConnected && !dlg.open) dlg.showModal();
    };
    dlg.addEventListener('close', onClose);
    return () => dlg.removeEventListener('close', onClose);
  }, []);

  useEffect(() => {
    if (result) doneRef.current?.focus();
  }, [result]);

  const reasonOk = !reasonRequired || SHORT_STR.test(reason);
  const ackOk = tier !== 'A' || acked;
  const canConfirm = disabledReason === null && !inFlight && reasonOk && ackOk && result === null;
  const why =
    result !== null || inFlight
      ? null
      : (disabledReason ??
        (!reasonOk ? '请填写原因（1–64 个 ASCII 可打印字符）' : !ackOk ? '请先勾选风险知情' : null));

  const onKeyDown = (evt: KeyboardEvent<HTMLDialogElement>) => {
    if (evt.key !== 'Enter' || evt.nativeEvent.isComposing) return;
    const target = evt.target;
    if (target instanceof HTMLTextAreaElement) return;
    if (target instanceof HTMLButtonElement && target !== confirmRef.current) return;
    // Enter never confirms a write, not even with focus on the confirm button.
    evt.preventDefault();
  };

  const close = result !== null ? (onDone ?? onCancel) : onCancel;
  const formDisabled = inFlight;

  return (
    <Dialog
      open={open}
      onClose={() => close()}
      tier={tier}
      title={title}
      titleIcon={<UiIcon icon={TIER_ICON[tier]} size={18} />}
      headerExtra={
        tier === 'A' ? (
          <Badge tone="danger">
            <UiIcon icon={DoorOpen} size={14} />
            <span>开门</span>
          </Badge>
        ) : null
      }
      description={
        <div className="qp-confirm-summary">
          <span className="qp-confirm-scope">
            范围 <ScopeBadge scopeKey={scopeKey} />
          </span>
          <div>{summary}</div>
        </div>
      }
      inFlight={inFlight}
      initialFocusRef={cancelRef}
      onKeyDown={onKeyDown}
      testId={testId}
      footer={
        result !== null ? (
          <Button ref={doneRef} variant="primary" onClick={() => close()} data-testid="confirm-done">
            关闭
          </Button>
        ) : (
          <>
            <Button ref={cancelRef} onClick={onCancel} disabled={inFlight} data-testid="confirm-cancel">
              取消
            </Button>
            <Button
              ref={confirmRef}
              variant={tier === 'C' ? 'primary' : 'danger'}
              disabled={!canConfirm}
              aria-describedby={why ? whyId : undefined}
              data-testid="confirm-submit"
              onClick={() => {
                if (canConfirm) onConfirm?.({ reason: reasonRequired ? reason : null });
              }}
            >
              {confirmLabel}
            </Button>
          </>
        )
      }
    >
      {result !== null ? (
        <ResultPanel result={result} />
      ) : (
        <>
          {children}
          {notice}
          {reasonRequired ? (
            <div className="qp-field">
              <label htmlFor={reasonId} className="qp-label">
                原因（1–64 个 ASCII 可打印字符；Enter 不提交）
              </label>
              <Input
                id={reasonId}
                className="font-mono"
                value={reason}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                disabled={formDisabled}
                aria-invalid={reason !== '' && !reasonOk ? true : undefined}
                onChange={(e) => setReason(e.currentTarget.value)}
              />
              {reasonPresets.length > 0 ? (
                <div className="qp-chip-row">
                  {reasonPresets.map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      className="qp-chip-btn"
                      disabled={formDisabled}
                      onClick={() => setReason(preset)}
                    >
                      {preset}
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
          {tier === 'A' ? (
            <label className="qp-ack-box">
              <input
                type="checkbox"
                checked={acked}
                disabled={formDisabled}
                data-testid="confirm-ack"
                onChange={(e) => setAcked(e.currentTarget.checked)}
              />
              <span className="inline-flex items-start gap-2">
                <UiIcon icon={ShieldAlert} size={16} />
                <span>{riskAckText}</span>
              </span>
            </label>
          ) : null}
          {requestKey ? (
            <p className="m-0 text-xs text-[var(--fg-3)]">
              请求键（审阅时冻结，仅发送一次）{' '}
              <code className="break-all font-mono" data-testid="confirm-request-key">
                {requestKey}
              </code>
            </p>
          ) : null}
          {inFlight ? (
            <p className="m-0 inline-flex items-center gap-2 text-[13px] text-[var(--fg-2)]" data-testid="confirm-progress">
              <UiIcon icon={LoaderCircle} size={16} />
              <span>{progress ?? '正在等待执行响应…'}</span>
            </p>
          ) : null}
          {why ? (
            <p id={whyId} className="qp-why" role="status">
              {why}
            </p>
          ) : null}
        </>
      )}
    </Dialog>
  );
}
