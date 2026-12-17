// Wizard state: one draft per (mode, strategy, db_id, boot_seq) in sessionStorage, upstream-edit invalidation,
// asynchronous fingerprints, deploy-mode pre-fill from the base generation, and the live views the steps need.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useLink, useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import {
  clearWizardDraft,
  computeParamsFingerprint,
  computeWizardFingerprint,
  createWizardDraft,
  loadWizardDraft,
  revalidateRestored,
  saveWizardDraft,
  wizardDraftKey,
  type WizardDraft,
  type WizardMode,
  type WizardStepNum,
} from '@/lib/domain';
import type { ViewSlot } from '@/lib/realtime';
import type {
  ConfigBlobData,
  GenerationSummaryRow,
  OperationsData,
  RuntimeInfoData,
  StrategyCatalogData,
  StrategyCatalogItem,
  StrategyGenerationsData,
} from '@/types/wire';

import { bookIdOf } from './wizardApi';
import { furthestReachable, wizardSteps, type StepView, type WizardFacts } from './wizardModel';

export const CATALOG_KEY = 'strategy_catalog';
export const ACTIVE_OPS_KEY = 'operations?active_only=true';

export interface WizardRestore {
  readonly step: WizardStepNum;
  /** Steps whose server answers must be re-obtained after the reload. */
  readonly recheck: readonly string[];
}

export interface WizardState {
  readonly mode: WizardMode;
  /** deploy mode: the strategy from the route. */
  readonly routeSid: string | null;
  readonly key: string | null;
  readonly draft: WizardDraft | null;
  /** Latest draft (for async answers that must be checked against what is current now). */
  readonly draftRef: { readonly current: WizardDraft | null };
  readonly update: (fn: (d: WizardDraft) => WizardDraft) => void;
  readonly setStep: (n: WizardStepNum) => void;
  readonly discard: () => void;
  readonly restored: WizardRestore | null;
  readonly dismissRestored: () => void;
  readonly touched: boolean;
  readonly steps: readonly StepView[];
  readonly facts: WizardFacts;
  readonly catalog: ViewSlot<StrategyCatalogData>;
  readonly catalogLive: boolean;
  readonly cat: StrategyCatalogItem | null;
  readonly ri: ViewSlot<RuntimeInfoData>;
  readonly activeOps: ViewSlot<OperationsData>;
  readonly base: GenerationSummaryRow | null;
  readonly baseParams: string | null;
  readonly baseBook: string | null;
  readonly generationsKey: string | null;
}

function slotLive(slot: ViewSlot): boolean {
  return slot.meta !== null && slot.status === 'ready' && !slot.stale;
}

export function useWizard(mode: WizardMode, routeSid: string | null): WizardState {
  const link = useLink();
  const connected = link.meta?.exec.connected ?? null;
  const key = connected && connected.db_id ? wizardDraftKey(mode, routeSid, connected.db_id, connected.boot_seq) : null;

  const [state, setState] = useState<{ key: string | null; draft: WizardDraft | null; touched: boolean; restored: WizardRestore | null }>({
    key: null,
    draft: null,
    touched: false,
    restored: null,
  });

  // (Re)load whenever the isolation key changes (first meta, or a new boot_seq / db_id).
  if (state.key !== key) {
    if (key === null) {
      setState({ key, draft: null, touched: false, restored: null });
    } else {
      const loaded = loadWizardDraft(key);
      if (loaded && loaded.draft.mode === mode && (routeSid === null || loaded.draft.strategyId === routeSid)) {
        const draft = revalidateRestored(loaded.draft);
        const recheck = draft.validatedFingerprint === null && loaded.draft.validatedFingerprint !== null ? ['⑤ 无副作用校验'] : [];
        setState({ key, draft, touched: true, restored: { step: loaded.draft.step, recheck } });
      } else {
        setState({ key, draft: createWizardDraft(mode, routeSid ?? ''), touched: false, restored: null });
      }
    }
  }

  const draft = state.key === key ? state.draft : null;
  const draftRef = useRef<WizardDraft | null>(draft);
  useEffect(() => {
    draftRef.current = draft;
  });

  // Persist only drafts the operator actually worked on; a pristine page never produces a "restored" banner.
  useEffect(() => {
    if (key !== null && draft !== null && state.touched) saveWizardDraft(key, draft);
  }, [key, draft, state.touched]);

  const update = useCallback((fn: (d: WizardDraft) => WizardDraft) => {
    setState((s) => {
      if (s.draft === null) return s;
      const next = fn(s.draft);
      return next === s.draft ? s : { ...s, draft: next, touched: true };
    });
  }, [setState]);

  const setStep = useCallback((n: WizardStepNum) => update((d) => (d.step === n ? d : { ...d, step: n })), [update]);

  const discard = useCallback(() => {
    if (key !== null) clearWizardDraft(key);
    setState({ key, draft: key === null ? null : createWizardDraft(mode, routeSid ?? ''), touched: false, restored: null });
  }, [key, mode, routeSid, setState]);

  const dismissRestored = useCallback(() => setState((s) => ({ ...s, restored: null })), [setState]);

  // ---- fingerprints (async SHA-256 over the exact texts)
  const [fps, setFps] = useState<{ sig: string; params: string; full: string } | null>(null);
  const fpSig = draft ? [draft.envId, draft.wheelSha256, draft.entryPoint, draft.paramsText, draft.bookText].join('\u0000') : '';
  useEffect(() => {
    if (draft === null) return undefined;
    let live = true;
    const d = draft;
    void Promise.all([computeParamsFingerprint(d), computeWizardFingerprint(d)]).then(([p, f]) => {
      if (live) setFps({ sig: fpSig, params: p, full: f });
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- fpSig captures every fingerprinted field
  }, [fpSig]);
  const fp = fps !== null && fps.sig === fpSig ? fps : null;

  // ---- live views
  const catalog = useView<StrategyCatalogData>(CATALOG_KEY);
  const ri = useView<RuntimeInfoData>('runtime_info');
  const activeOps = useView<OperationsData>(ACTIVE_OPS_KEY);
  const catalogLive = slotLive(catalog);
  const sid = draft?.strategyId ?? routeSid ?? '';
  const cat = catalog.data?.items.find((c) => c.strategy_id === sid) ?? null;

  const generationsKey = mode === 'deploy' && routeSid !== null ? viewKey('strategy_generations', { strategy_id: routeSid }) : null;
  const generations = useView<StrategyGenerationsData>(generationsKey);
  const routeCat = routeSid === null ? null : (catalog.data?.items.find((c) => c.strategy_id === routeSid) ?? null);
  const baseGen = draft?.baseGeneration ?? routeCat?.active_generation ?? routeCat?.latest_generation ?? null;
  const gens = generations.data?.items ?? routeCat?.recent_generations ?? [];
  const base = mode === 'deploy' && baseGen !== null ? (gens.find((g) => g.generation === baseGen) ?? null) : null;
  const paramsBlob = useView<ConfigBlobData>(base ? viewKey('config_blob', { kind: 'PARAMS', sha256: base.params_hash }) : null);
  const bookBlob = useView<ConfigBlobData>(base ? viewKey('config_blob', { kind: 'BOOK_CONFIG', sha256: base.book_cfg_hash }) : null);
  const baseParams = base && paramsBlob.data?.sha256 === base.params_hash ? paramsBlob.data.body : null;
  const baseBookText = base && bookBlob.data?.sha256 === base.book_cfg_hash ? bookBlob.data.body : null;

  // deploy mode: pre-fill a pristine draft once from the base generation (identity, env and both config texts).
  if (
    mode === 'deploy' &&
    !state.touched &&
    draft !== null &&
    draft.baseGeneration === null &&
    base !== null &&
    baseParams !== null &&
    baseBookText !== null
  ) {
    setState({
      ...state,
      draft: {
        ...draft,
        baseGeneration: base.generation,
        wheelSha256: base.wheel_sha256,
        entryPoint: base.entry_point,
        envId: base.env_id,
        paramsText: baseParams,
        bookText: baseBookText,
      },
    });
  }

  const facts: WizardFacts = useMemo(
    () => ({
      paramsFp: fp?.params ?? null,
      fullFp: fp?.full ?? null,
      catalogLive,
      idTaken: cat !== null,
      baseBook: bookIdOf(baseBookText),
      alreadyRunning:
        draft !== null &&
        draft.stepTx.switch.state === 'EXECUTED' &&
        cat !== null &&
        cat.desired_state === 'RUNNING' &&
        cat.active_generation === draft.stepTx.deploy.generation,
    }),
    [fp, catalogLive, cat, baseBookText, draft],
  );

  const steps = useMemo(() => (draft ? wizardSteps(draft, facts, draft.step) : []), [draft, facts]);

  // Never show a step beyond the furthest reachable one (e.g. a restored draft whose answers need re-checking).
  if (draft !== null && steps.length > 0 && fp !== null && catalogLive) {
    const far = furthestReachable(steps);
    if (draft.step > far) setState({ ...state, draft: { ...draft, step: far } });
  }

  return {
    mode,
    routeSid,
    key,
    draft,
    draftRef,
    update,
    setStep,
    discard,
    restored: state.restored,
    dismissRestored,
    touched: state.touched,
    steps,
    facts,
    catalog,
    catalogLive,
    cat,
    ri,
    activeOps,
    base,
    baseParams,
    baseBook: baseBookText,
    generationsKey,
  };
}
