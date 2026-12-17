// 8-step strategy wizard draft FSM & sessionStorage isolation (§4.7).
// - Storage key: qp.web.wizard.v1:${mode}:${sid|'new'}:${db_id}:${boot_seq}
// - Upstream edits automatically invalidate downstream fingerprints:
//     wheel / entryPoint / envId -> paramsCheckedFingerprint & validatedFingerprint
//     paramsText -> paramsCheckedFingerprint & validatedFingerprint
//     bookText -> validatedFingerprint
// - Steps ⑥ (deploy), ⑦ (switch), ⑧ (start) each have an independent stepTx FSM:
//     IDLE -> CONFIRMING -> IN_FLIGHT -> EXECUTED | REJECTED | UNKNOWN
//   EXECUTED is permanently read-only; UNKNOWN locks the original requestKey for receipt recovery.
// - Restored drafts NEVER auto-submit.

import { parseStoredJson, stringifyStoredJson } from '@/lib/json';
import type { VerStr } from '@/lib/num';
import { sha256Hex, type StorageLike } from '@/lib/writes';
import type { StrategyCatalogItem } from '@/types/wire';

export type WizardMode = 'create' | 'deploy';
export type WizardStepNum = 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8;
export type WizardTxKey = 'deploy' | 'switch' | 'start';
export type StepTxState = 'IDLE' | 'CONFIRMING' | 'IN_FLIGHT' | 'EXECUTED' | 'REJECTED' | 'UNKNOWN';

export interface StepTx {
  readonly state: StepTxState;
  readonly requestKey: string | null;
  readonly operationId: string | null;
  readonly generation: VerStr | null;
  readonly error: string | null;
}

/** Result of `qp deploy check-params` for the draft's (env, entry point, params text). */
export interface ParamsCheckRecord {
  readonly ok: boolean;
  readonly errors: readonly string[];
  readonly warnings: readonly string[];
  /** Canonical params text produced inside the sealed env (sent verbatim as params_canonical). */
  readonly paramsCanonical: string | null;
  /** sha256(params_canonical) — the GenerationSpec.params_hash. */
  readonly paramsHash: string | null;
  readonly planHash: string | null;
  /** Normalised trigger plan summary (`{schedules, windows}`), shown read-only. */
  readonly summary: unknown;
  readonly capabilities: readonly string[];
}

/** Result of the side-effect-free `strat_validate` for the draft's full fingerprint. */
export interface ValidationRecord {
  readonly valid: boolean;
  readonly errors: readonly string[];
  readonly warnings: readonly string[];
  /** Canonical book_config sha256 computed by qp-exec (the GenerationSpec.book_cfg_hash). */
  readonly configSha256: string | null;
}

export interface WizardDraft {
  readonly version: 1;
  readonly mode: WizardMode;
  readonly strategyId: string;
  readonly step: WizardStepNum;
  readonly wheel: string;
  readonly wheelSha256: string;
  readonly entryPoint: string;
  readonly envId: string;
  readonly buildJobId: string | null;
  readonly paramsText: string;
  readonly bookText: string;
  readonly paramsCheckedFingerprint: string | null;
  readonly validatedFingerprint: string | null;
  /** deploy mode: the generation the draft was pre-filled from (diff base); null for new strategies. */
  readonly baseGeneration: VerStr | null;
  readonly paramsCheck: ParamsCheckRecord | null;
  readonly validation: ValidationRecord | null;
  readonly stepTx: {
    readonly deploy: StepTx;
    readonly switch: StepTx;
    readonly start: StepTx;
  };
}

export function wizardDraftKey(
  mode: WizardMode,
  strategyId: string | null | undefined,
  dbId: string,
  bootSeq: VerStr | string,
): string {
  const sid = strategyId && strategyId.length > 0 ? strategyId : 'new';
  return `qp.web.wizard.v1:${mode}:${sid}:${dbId}:${bootSeq}`;
}

export function emptyStepTx(): StepTx {
  return Object.freeze({
    state: 'IDLE',
    requestKey: null,
    operationId: null,
    generation: null,
    error: null,
  });
}

export function createWizardDraft(mode: WizardMode, strategyId = ''): WizardDraft {
  return {
    version: 1,
    mode,
    strategyId,
    step: 1,
    wheel: '',
    wheelSha256: '',
    entryPoint: '',
    envId: '',
    buildJobId: null,
    paramsText: '{}',
    bookText: '{}',
    paramsCheckedFingerprint: null,
    validatedFingerprint: null,
    baseGeneration: null,
    paramsCheck: null,
    validation: null,
    stepTx: {
      deploy: emptyStepTx(),
      switch: emptyStepTx(),
      start: emptyStepTx(),
    },
  };
}

/** Deterministic SHA-256 fingerprint over (env_id, wheel_sha256, entry_point, params_text, book_text). */
export async function computeWizardFingerprint(
  draft: Pick<WizardDraft, 'envId' | 'wheelSha256' | 'entryPoint' | 'paramsText' | 'bookText'>,
): Promise<string> {
  const canonical = stringifyStoredJson([
    draft.envId,
    draft.wheelSha256,
    draft.entryPoint,
    draft.paramsText,
    draft.bookText,
  ]);
  return sha256Hex(canonical);
}

/** Compute fingerprint for step ④ check-params (env_id, wheel_sha256, entry_point, params_text). */
export async function computeParamsFingerprint(
  draft: Pick<WizardDraft, 'envId' | 'wheelSha256' | 'entryPoint' | 'paramsText'>,
): Promise<string> {
  const canonical = stringifyStoredJson([
    draft.envId,
    draft.wheelSha256,
    draft.entryPoint,
    draft.paramsText,
  ]);
  return sha256Hex(canonical);
}

/**
 * Upstream artifact edit (wheel / wheelSha256 / entryPoint / envId):
 * invalidates BOTH params check and full validation fingerprints.
 */
export function editWizardArtifact(
  draft: WizardDraft,
  patch: Partial<Pick<WizardDraft, 'strategyId' | 'wheel' | 'wheelSha256' | 'entryPoint' | 'envId' | 'buildJobId'>>,
): WizardDraft {
  const changed =
    (patch.wheel !== undefined && patch.wheel !== draft.wheel) ||
    (patch.wheelSha256 !== undefined && patch.wheelSha256 !== draft.wheelSha256) ||
    (patch.entryPoint !== undefined && patch.entryPoint !== draft.entryPoint) ||
    (patch.envId !== undefined && patch.envId !== draft.envId) ||
    (patch.strategyId !== undefined && patch.strategyId !== draft.strategyId);

  return {
    ...draft,
    ...patch,
    paramsCheckedFingerprint: changed ? null : draft.paramsCheckedFingerprint,
    validatedFingerprint: changed ? null : draft.validatedFingerprint,
    paramsCheck: changed ? null : draft.paramsCheck,
    validation: changed ? null : draft.validation,
  };
}

/** Editing paramsText invalidates paramsCheckedFingerprint and validatedFingerprint. */
export function editWizardParams(draft: WizardDraft, paramsText: string): WizardDraft {
  if (paramsText === draft.paramsText) return draft;
  return {
    ...draft,
    paramsText,
    paramsCheckedFingerprint: null,
    validatedFingerprint: null,
    paramsCheck: null,
    validation: null,
  };
}

/** Editing bookText invalidates validatedFingerprint (params check remains valid). */
export function editWizardBook(draft: WizardDraft, bookText: string): WizardDraft {
  if (bookText === draft.bookText) return draft;
  return {
    ...draft,
    bookText,
    validatedFingerprint: null,
    validation: null,
  };
}

export function recordParamsChecked(draft: WizardDraft, fingerprint: string): WizardDraft {
  return { ...draft, paramsCheckedFingerprint: fingerprint };
}

export function recordValidated(draft: WizardDraft, fingerprint: string): WizardDraft {
  return { ...draft, validatedFingerprint: fingerprint };
}

/**
 * Record a check-params answer computed for `fingerprint`. Ignored when the draft moved on meanwhile (stale answer);
 * only an `ok` answer marks params as checked. A new check always invalidates the downstream validation.
 */
export async function recordParamsCheck(draft: WizardDraft, fingerprint: string, rec: ParamsCheckRecord): Promise<WizardDraft | null> {
  if ((await computeParamsFingerprint(draft)) !== fingerprint) return null;
  return {
    ...draft,
    paramsCheck: rec,
    paramsCheckedFingerprint: rec.ok ? fingerprint : null,
    validatedFingerprint: null,
    validation: null,
  };
}

/** Record a strat_validate answer computed for `fingerprint`; only `valid` marks the draft as validated. */
export async function recordValidation(draft: WizardDraft, fingerprint: string, rec: ValidationRecord): Promise<WizardDraft | null> {
  if ((await computeWizardFingerprint(draft)) !== fingerprint) return null;
  return { ...draft, validation: rec, validatedFingerprint: rec.valid ? fingerprint : null };
}

/** Steps ①–⑤ are frozen once step ⑥ has left IDLE/REJECTED: what was (or may have been) registered cannot change. */
export function draftFrozen(draft: WizardDraft): boolean {
  const st = draft.stepTx.deploy.state;
  return st !== 'IDLE' && st !== 'REJECTED';
}

/**
 * Prepare a restored draft for review: server answers are kept for display, but unless step ⑥ already left IDLE the
 * side-effect-free validation must be re-run (the platform may have changed while the page was away).
 */
export function revalidateRestored(draft: WizardDraft): WizardDraft {
  if (draftFrozen(draft) || draft.validatedFingerprint === null) return draft;
  return { ...draft, validatedFingerprint: null, validation: null };
}

const VALID_TRANSITIONS: Readonly<Record<StepTxState, readonly StepTxState[]>> = Object.freeze({
  IDLE: ['CONFIRMING'],
  CONFIRMING: ['IDLE', 'IN_FLIGHT'],
  IN_FLIGHT: ['EXECUTED', 'REJECTED', 'UNKNOWN'],
  EXECUTED: [], // Permanently read-only
  REJECTED: ['IDLE', 'CONFIRMING'],
  UNKNOWN: ['EXECUTED', 'REJECTED'], // Resolved strictly via receipt check
});

/**
 * Transition one of step ⑥ (deploy), ⑦ (switch), or ⑧ (start).
 * Enforces: EXECUTED is permanently read-only; UNKNOWN locks requestKey until receipt resolution.
 */
export function transitionStepTx(
  draft: WizardDraft,
  step: WizardTxKey,
  next: Partial<StepTx> & { readonly state: StepTxState },
): WizardDraft {
  const cur = draft.stepTx[step];
  const allowed = VALID_TRANSITIONS[cur.state];
  if (!allowed.includes(next.state)) {
    throw new Error(`wizard step ${step}: illegal transition ${cur.state} -> ${next.state}`);
  }
  if (cur.state === 'UNKNOWN' && next.requestKey !== undefined && next.requestKey !== cur.requestKey) {
    throw new Error(`wizard step ${step}: UNKNOWN locked to requestKey ${cur.requestKey ?? 'null'}`);
  }
  const merged: StepTx = Object.freeze({
    state: next.state,
    requestKey: next.state === 'IDLE' ? null : (next.requestKey ?? cur.requestKey),
    operationId: next.operationId !== undefined ? next.operationId : cur.operationId,
    generation: next.generation !== undefined ? next.generation : cur.generation,
    error: next.state === 'EXECUTED' || next.state === 'IDLE' ? null : (next.error !== undefined ? next.error : cur.error),
  });
  return {
    ...draft,
    stepTx: {
      ...draft.stepTx,
      [step]: merged,
    },
  };
}

/** Step ⑥ deploy may submit only when validatedFingerprint matches current fingerprint and tx is open. */
export function canSubmitDeploy(draft: WizardDraft, currentFingerprint: string): boolean {
  const st = draft.stepTx.deploy.state;
  if (st === 'EXECUTED' || st === 'IN_FLIGHT' || st === 'UNKNOWN') return false;
  return draft.validatedFingerprint !== null && draft.validatedFingerprint === currentFingerprint;
}

/**
 * Step ⑦ switch unlocks ONLY after step ⑥ EXECUTED AND the new generation appears in a LIVE strategy_catalog.
 */
export function canSubmitSwitch(
  draft: WizardDraft,
  catalogItem: StrategyCatalogItem | null | undefined,
  catalogLive: boolean,
): boolean {
  const dep = draft.stepTx.deploy;
  const sw = draft.stepTx.switch;
  if (dep.state !== 'EXECUTED' || dep.generation === null) return false;
  if (sw.state === 'EXECUTED' || sw.state === 'IN_FLIGHT' || sw.state === 'UNKNOWN') return false;
  if (!catalogLive || !catalogItem) return false;
  const hasGen =
    catalogItem.latest_generation === dep.generation ||
    (catalogItem.recent_generations ?? []).some((g) => g.generation === dep.generation);
  return hasGen;
}

/** Step ⑧ start unlocks after step ⑦ EXECUTED (and tx is not locked/done). */
export function canSubmitStart(draft: WizardDraft): boolean {
  if (draft.stepTx.switch.state !== 'EXECUTED') return false;
  const st = draft.stepTx.start.state;
  return st !== 'EXECUTED' && st !== 'IN_FLIGHT' && st !== 'UNKNOWN';
}

function sanitizeRestoredTx(tx: StepTx | undefined): StepTx {
  if (!tx || typeof tx !== 'object') return emptyStepTx();
  // Never auto-submit on restore: CONFIRMING reverts to IDLE; IN_FLIGHT becomes UNKNOWN to force receipt check.
  if (tx.state === 'CONFIRMING') {
    return Object.freeze({ ...tx, state: 'IDLE', requestKey: null });
  }
  if (tx.state === 'IN_FLIGHT') {
    return Object.freeze({
      ...tx,
      state: tx.requestKey ? 'UNKNOWN' : 'IDLE',
    });
  }
  return Object.freeze({ ...tx });
}

export interface LoadedWizardDraft {
  readonly draft: WizardDraft;
  readonly restored: true;
  readonly autoSubmit: false;
}

export function saveWizardDraft(key: string, draft: WizardDraft, storage?: StorageLike | null): void {
  const store = storage ?? globalThis.sessionStorage ?? null;
  try {
    store?.setItem(key, stringifyStoredJson(draft));
  } catch {
    // Storage unavailable or full
  }
}

/** Restore a persisted draft. Guaranteed `autoSubmit: false`; never re-sends in-flight writes. */
export function loadWizardDraft(key: string, storage?: StorageLike | null): LoadedWizardDraft | null {
  const store = storage ?? globalThis.sessionStorage ?? null;
  try {
    const raw = store?.getItem(key);
    if (!raw) return null;
    const parsed = parseStoredJson(raw);
    if (!parsed || typeof parsed !== 'object') return null;
    const rec = parsed as Partial<WizardDraft>;
    if (rec.version !== 1 || (rec.mode !== 'create' && rec.mode !== 'deploy')) return null;
    const base = createWizardDraft(rec.mode, typeof rec.strategyId === 'string' ? rec.strategyId : '');
    const draft: WizardDraft = {
      ...base,
      ...rec,
      stepTx: {
        deploy: sanitizeRestoredTx(rec.stepTx?.deploy),
        switch: sanitizeRestoredTx(rec.stepTx?.switch),
        start: sanitizeRestoredTx(rec.stepTx?.start),
      },
    };
    return { draft, restored: true, autoSubmit: false };
  } catch {
    return null;
  }
}

export function clearWizardDraft(key: string, storage?: StorageLike | null): void {
  const store = storage ?? globalThis.sessionStorage ?? null;
  try {
    store?.removeItem?.(key);
  } catch {
    // ignore
  }
}
