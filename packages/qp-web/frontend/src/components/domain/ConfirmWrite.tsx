import { DoorOpen, ShieldAlert, TriangleAlert } from 'lucide-react';
import { useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';

import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { Input } from '@/components/ui/Input';
import { UiIcon } from '@/components/ui/UiIcon';

import { ScopeBadge } from './ScopeBadge';

/** qp ShortStr: 1–64 printable ASCII, no leading/trailing space. */
export const SHORT_STR = /^[!-~](?:[ -~]{0,62}[!-~])?$/;

export type ConfirmTier = 'A' | 'B' | 'C';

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
  readonly onConfirm: (input: { readonly reason: string | null }) => void;
  readonly onCancel: () => void;
  readonly testId?: string;
}

const TIER_ICON = { A: DoorOpen, B: ShieldAlert, C: TriangleAlert } as const;

/**
 * Three-tier write confirmation (native <dialog>). Initial focus is always on 「取消」, Enter never confirms,
 * tier A additionally needs a ticked risk acknowledgement and carries a 3px danger strip and an 「开门」 badge.
 */
export function ConfirmWrite(props: ConfirmWriteProps) {
  if (!props.open) return null;
  return <ConfirmWriteBody {...props} />;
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
  onConfirm,
  onCancel,
  testId,
}: ConfirmWriteProps) {
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const confirmRef = useRef<HTMLButtonElement | null>(null);
  const reasonId = useId();
  const whyId = useId();
  const [reason, setReason] = useState('');
  const [acked, setAcked] = useState(false);

  const reasonOk = !reasonRequired || SHORT_STR.test(reason);
  const ackOk = tier !== 'A' || acked;
  const canConfirm = disabledReason === null && !inFlight && reasonOk && ackOk;
  const why =
    disabledReason ??
    (!reasonOk ? '请填写原因（1–64 个 ASCII 可打印字符）' : !ackOk ? '请先勾选风险知情' : null);

  const onKeyDown = (evt: KeyboardEvent<HTMLDialogElement>) => {
    if (evt.key !== 'Enter' || evt.nativeEvent.isComposing) return;
    const target = evt.target;
    if (target instanceof HTMLTextAreaElement) return;
    if (target instanceof HTMLButtonElement && target !== confirmRef.current) return;
    // Enter never confirms a write, not even with focus on the confirm button.
    evt.preventDefault();
  };

  return (
    <Dialog
      open={open}
      onClose={() => onCancel()}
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
              if (canConfirm) onConfirm({ reason: reasonRequired ? reason : null });
            }}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      {children}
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
            aria-invalid={reason !== '' && !reasonOk ? true : undefined}
            onChange={(e) => setReason(e.currentTarget.value)}
          />
          {reasonPresets.length > 0 ? (
            <div className="qp-chip-row">
              {reasonPresets.map((preset) => (
                <button key={preset} type="button" className="qp-chip-btn" onClick={() => setReason(preset)}>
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
            data-testid="confirm-ack"
            onChange={(e) => setAcked(e.currentTarget.checked)}
          />
          <span className="inline-flex items-start gap-2">
            <UiIcon icon={ShieldAlert} size={16} />
            <span>{riskAckText}</span>
          </span>
        </label>
      ) : null}
      {why ? (
        <p id={whyId} className="qp-why" role="status">
          {why}
        </p>
      ) : null}
    </Dialog>
  );
}
