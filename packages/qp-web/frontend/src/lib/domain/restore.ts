// Browser-driven serial restore of the last-run list:
// one confirmation, N request keys, strictly one start at a time, stop at first non-success.

import { prevDec, type VerStr } from '@/lib/num';
import type { StrategyCatalogItem } from '@/types/wire';

export const ROW_STATES = Object.freeze([
  'PENDING',
  'SENDING',
  'WAITING',
  'SUCCEEDED',
  'FAILED',
  'SKIPPED',
] as const);

export type RestoreRowState = (typeof ROW_STATES)[number];

export interface RestoreProgressRow<T extends { readonly strategy_id: string }> {
  readonly row: T;
  readonly strategy_id: string;
  state: RestoreRowState;
  reason: string | null;
  operation_id?: string | undefined;
}

export type RestoreStartResult =
  | { readonly ok: true; readonly operation_id: string }
  | { readonly ok: false; readonly reason?: string | undefined };

export interface SerialRestoreHooks<T extends { readonly strategy_id: string }> {
  readonly start: (row: RestoreProgressRow<T>) => Promise<RestoreStartResult>;
  readonly waitOperation: (operationId: string) => Promise<string>;
  readonly onUpdate?: ((rows: readonly RestoreProgressRow<T>[]) => void) | undefined;
  readonly shouldStop?: (() => boolean) | undefined;
}

export async function runSerialRestore<T extends { readonly strategy_id: string }>(
  rows: readonly T[],
  hooks: SerialRestoreHooks<T>,
): Promise<RestoreProgressRow<T>[]> {
  const { start, waitOperation, onUpdate = () => {}, shouldStop = () => false } = hooks;
  const out: RestoreProgressRow<T>[] = rows.map((r) => ({
    row: r,
    strategy_id: r.strategy_id,
    state: 'PENDING',
    reason: null,
  }));
  const emit = (): void => onUpdate(out.map((r) => ({ ...r })));
  emit();

  for (let i = 0; i < out.length; i += 1) {
    const cur = out[i];
    if (!cur) break;
    if (shouldStop()) {
      for (let j = i; j < out.length; j += 1) {
        const tail = out[j];
        if (tail) tail.state = 'SKIPPED';
      }
      emit();
      return out;
    }
    cur.state = 'SENDING';
    emit();
    let accepted: RestoreStartResult;
    try {
      accepted = await start(cur);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      accepted = { ok: false, reason: msg };
    }
    if (!accepted.ok) {
      cur.state = 'FAILED';
      cur.reason = accepted.reason ?? 'REJECTED';
      for (let j = i + 1; j < out.length; j += 1) {
        const tail = out[j];
        if (tail) tail.state = 'SKIPPED';
      }
      emit();
      return out;
    }
    cur.state = 'WAITING';
    cur.operation_id = accepted.operation_id;
    emit();
    const final = await waitOperation(accepted.operation_id);
    if (final !== 'SUCCEEDED') {
      cur.state = 'FAILED';
      cur.reason = final;
      for (let j = i + 1; j < out.length; j += 1) {
        const tail = out[j];
        if (tail) tail.state = 'SKIPPED';
      }
      emit();
      return out;
    }
    cur.state = 'SUCCEEDED';
    emit();
  }
  return out;
}

export interface ExcludedCandidate<T> {
  readonly item: T;
  readonly strategy_id: string;
  readonly why: string;
}

export interface LastRunResult<T> {
  readonly candidates: readonly T[];
  readonly excluded: readonly ExcludedCandidate<T>[];
}

/**
 * Candidates: last_run.boot_seq == prevDec(bootSeq) (exact BigInt subtraction via lib/num)
 * and active_generation unchanged.
 */
export function lastRunCandidates<
  T extends Pick<StrategyCatalogItem, 'strategy_id' | 'active_generation' | 'last_run'>,
>(catalogItems: readonly T[], bootSeq: VerStr | string | null | undefined): LastRunResult<T> {
  if (bootSeq === null || bootSeq === undefined) return { candidates: [], excluded: [] };
  const prev = prevDec(bootSeq);
  const candidates: T[] = [];
  const excluded: ExcludedCandidate<T>[] = [];
  for (const s of catalogItems) {
    if (!s.last_run || s.last_run.boot_seq !== prev) continue;
    if (s.active_generation === null) {
      excluded.push({ item: s, strategy_id: s.strategy_id, why: '已无激活代次' });
    } else if (s.active_generation !== s.last_run.generation) {
      excluded.push({
        item: s,
        strategy_id: s.strategy_id,
        why: `激活代次已变为 #${s.active_generation}`,
      });
    } else {
      candidates.push(s);
    }
  }
  return { candidates, excluded };
}
