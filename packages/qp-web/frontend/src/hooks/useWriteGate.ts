import type { ViewSlot } from '@/lib/realtime';
import { evaluateWriteGate, type GatedAction, type ReceiptRecord, type WriteGateResult } from '@/lib/writes';
import type { RuntimeInfoData } from '@/types/wire';

import { useReceipts } from './useReceipts';
import { useLink, useView } from './useRealtime';

/** Unresolved UNKNOWN receipt for (action, scope_key) that blocks a re-send (§4.6; PRIOR_BOOT never blocks). */
export function blockingReceipt(
  receipts: readonly ReceiptRecord[],
  action: string,
  scopeKey: string,
): ReceiptRecord | null {
  return (
    receipts.find(
      (r) => r.state === 'UNKNOWN' && r.action === action && r.scope_key === scopeKey && r.audit_outcome !== 'PRIOR_BOOT',
    ) ?? null
  );
}

export interface WriteGateSpec {
  readonly action: GatedAction;
  readonly scopeKey: string;
  readonly views?: Readonly<Record<string, ViewSlot | undefined>> | undefined;
  readonly requiredViews?: readonly string[] | undefined;
  readonly cancelOpen?: boolean | undefined;
}

/** The §4.6 gate for an entry button; evaluated with the same inputs the confirm dialog uses. */
export function useWriteGate(spec: WriteGateSpec): WriteGateResult {
  const link = useLink();
  const runtimeInfo = useView<RuntimeInfoData>('runtime_info');
  const receipts = useReceipts();
  return evaluateWriteGate({
    action: spec.action,
    scopeKey: spec.scopeKey,
    link,
    runtimeInfo,
    views: spec.views,
    requiredViews: spec.requiredViews,
    cancelOpen: spec.cancelOpen,
    blockingReceipt: blockingReceipt(receipts, spec.action, spec.scopeKey),
  });
}
