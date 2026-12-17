// Steps ⑥ 登记 / ⑦ 激活 / ⑧ 启动: three independent confirmations, each with its own frozen request key and its own
// IDLE → CONFIRMING → IN_FLIGHT → EXECUTED | REJECTED | UNKNOWN record in the draft. Nothing is ever chained or replayed.

import { CalendarClock, FilePlus2, GitCompare, Play } from 'lucide-react';
import { useEffect, useState, type ReactNode } from 'react';

import { ConfirmWrite, writeResultPanel, type ConfirmResult } from '@/components/domain/ConfirmWrite';
import type { TriggerPlanSummary } from '@/components/domain/TriggerPlanPanel';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useClock, useEngine, useLink } from '@/hooks/useRealtime';
import { receiptFeed, useReceipts } from '@/hooks/useReceipts';
import { wireJson } from '@/lib/json';
import {
  canSubmitDeploy,
  canSubmitStart,
  canSubmitSwitch,
  deployExpect,
  transitionStepTx,
  type StepTx,
  type StepTxState,
  type WizardDraft,
  type WizardTxKey,
} from '@/lib/domain';
import { cmpDec, type VerStr } from '@/lib/num';
import { marketHmsUs } from '@/lib/time';
import { classifyWriteTier, errorText, evaluateWriteGate, newRequestKey, type GatedAction, type WriteRoutePath } from '@/lib/writes';

import { ACTIVE_OPS_KEY, CATALOG_KEY, type WizardState } from './useWizard';
import { BookConfigError, bookConfigWire } from './wizardApi';
import { sendWizardWrite } from './wizardWrites';

type Params = Readonly<Record<string, unknown>>;

/** Apply a step transition, ignoring one the FSM forbids (e.g. a late answer after the state moved on). */
function tx(d: WizardDraft, key: WizardTxKey, next: Partial<StepTx> & { readonly state: StepTxState }): WizardDraft {
  try {
    return transitionStepTx(d, key, next);
  } catch {
    return d;
  }
}

/** Fixed-time triggers whose exchange-local time today has already passed (they are not made up after start). */
export function passedSchedules(summary: unknown, nowUs: string | null): { id: string; at: string }[] {
  const hms = marketHmsUs(nowUs);
  if (hms === null || summary === null || typeof summary !== 'object') return [];
  const schedules = (summary as TriggerPlanSummary).schedules ?? [];
  const norm = (at: string) => (/^\d{2}:\d{2}$/.test(at) ? `${at}:00` : at);
  return schedules.filter((s) => typeof s.at === 'string' && norm(s.at) <= hms).map((s) => ({ id: s.id, at: s.at }));
}

interface TxSpec {
  readonly key: WizardTxKey;
  readonly route: WriteRoutePath & GatedAction;
  readonly title: string;
  readonly openLabel: string;
  readonly confirmLabel: string;
  readonly icon: typeof Play;
  /** Envelope params from the rows the operator sees now, or why they cannot be pinned. */
  readonly pins: Params | string;
  /** Pins shown in the review (wire values). */
  readonly display: (p: Params) => readonly (readonly [string, string])[];
  readonly summary: ReactNode;
  readonly riskAck?: string;
  /** Only ⑥ asks for text (it becomes the registration note); ⑦⑧ carry no reason field. */
  readonly reasonRequired: boolean;
  /** Map the reason the operator typed into the params (deploy: the registration note). */
  readonly withReason?: (p: Params, reason: string | null) => Params;
  readonly executedFields: (result: Readonly<Record<string, unknown>> | null) => Partial<StepTx>;
  readonly executedText: (t: StepTx) => string;
  /** UNKNOWN resolved by a COMMITTED receipt: the fields to record, or null while the catalog has not caught up. */
  readonly resolveCommitted: () => Partial<StepTx> | null;
  readonly refetch: readonly string[];
}

function TxPanel({ w, draft, spec, children }: { w: WizardState; draft: WizardDraft; spec: TxSpec; children?: ReactNode }) {
  const engine = useEngine();
  const link = useLink();
  const receipts = useReceipts();
  const t = draft.stepTx[spec.key];
  const scopeKey = `STRATEGY:${draft.strategyId}`;
  const [pending, setPending] = useState<{ requestKey: string; params: Params; sig: string } | null>(null);
  const [inFlight, setInFlight] = useState(false);
  const [result, setResult] = useState<ConfirmResult | null>(null);
  const [notSent, setNotSent] = useState<string | null>(null);
  const update = w.update;

  const views = { [CATALOG_KEY]: w.catalog, [ACTIVE_OPS_KEY]: w.activeOps };
  const gate = evaluateWriteGate({
    action: spec.route,
    scopeKey,
    link,
    runtimeInfo: w.ri,
    views,
    requiredViews: [CATALOG_KEY, ACTIVE_OPS_KEY],
    blockingReceipt: receiptFeed.ledger.blocking(spec.route, scopeKey),
  });
  const tier = classifyWriteTier(spec.route, scopeKey);
  const pinReason = typeof spec.pins === 'string' ? spec.pins : null;
  const txBlock =
    t.state === 'EXECUTED'
      ? '本步已执行（永久只读）'
      : t.state === 'UNKNOWN'
        ? '结果未知：请求键已锁定，等待回执；不得重发'
        : t.state === 'IN_FLIGHT'
          ? '已发送，等待应答'
          : null;
  const why = txBlock ?? pinReason ?? gate.reason;

  // UNKNOWN is resolved only by the receipt ledger (audit receipt), never by re-sending.
  const rec = t.requestKey ? (receipts.find((r) => r.request_key === t.requestKey) ?? null) : null;
  const resolved = t.state === 'UNKNOWN' && rec?.state === 'EXECUTED' ? spec.resolveCommitted() : null;
  const resolvedSig = resolved ? wireJson(resolved as Params) : null;
  const rejectedByReceipt = t.state === 'UNKNOWN' && (rec?.state === 'REJECTED' || rec?.state === 'CONFLICT') ? (rec.code ?? rec.state) : null;
  useEffect(() => {
    if (resolved !== null) update((d) => tx(d, spec.key, { state: 'EXECUTED', ...resolved }));
    else if (rejectedByReceipt !== null) update((d) => tx(d, spec.key, { state: 'REJECTED', error: rejectedByReceipt }));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- resolvedSig is the value identity of `resolved`
  }, [resolvedSig, rejectedByReceipt, spec.key, update]);

  const open = () => {
    if (typeof spec.pins === 'string' || why !== null) return;
    // The request key is generated and frozen when the review opens; it is never reused.
    const requestKey = newRequestKey();
    update((d) => tx(d, spec.key, { state: 'CONFIRMING', requestKey }));
    setPending({ requestKey, params: spec.pins, sig: wireJson(spec.pins) });
    setResult(null);
    setNotSent(null);
  };

  const close = () => {
    if (inFlight) return;
    if (result === null) update((d) => (d.stepTx[spec.key].state === 'CONFIRMING' ? tx(d, spec.key, { state: 'IDLE' }) : d));
    setPending(null);
    setResult(null);
    setNotSent(null);
  };

  const confirm = async (reason: string | null) => {
    if (pending === null) return;
    const params = spec.withReason ? spec.withReason(pending.params, reason) : pending.params;
    setInFlight(true);
    setNotSent(null);
    const out = await sendWizardWrite(engine, link, {
      route: spec.route,
      scopeKey,
      params,
      requestKey: pending.requestKey,
      onSending: () => update((d) => tx(d, spec.key, { state: 'IN_FLIGHT', requestKey: pending.requestKey })),
    });
    setInFlight(false);
    if (out.kind === 'NOT_SENT') {
      setNotSent(out.reason);
      return;
    }
    const { res, result: body } = out;
    if (res.outcome === 'EXECUTED') {
      update((d) => tx(d, spec.key, { state: 'EXECUTED', ...spec.executedFields(body) }));
      engine.refetch(spec.refetch);
    } else if (res.outcome === 'REJECTED') {
      update((d) => tx(d, spec.key, { state: 'REJECTED', error: res.receipt.code ?? 'REJECTED' }));
    } else {
      update((d) => tx(d, spec.key, { state: 'UNKNOWN', error: res.receipt.code ?? null }));
    }
    setResult(writeResultPanel(res));
  };

  const changed =
    pending !== null && result === null && !inFlight && (typeof spec.pins === 'string' || wireJson(spec.pins) !== pending.sig)
      ? '页面所依据的对象版本已变化：请取消后按当前视图重新审阅'
      : null;

  return (
    <div className="flex flex-col gap-3" data-testid={`tx-${spec.key}`}>
      {children}
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant={tier === 'C' ? 'primary' : 'danger'}
          disabled={why !== null}
          data-testid={`btn-open-${spec.key}`}
          data-tier={tier}
          onClick={open}
        >
          <UiIcon icon={spec.icon} size={16} />
          <span>{t.state === 'REJECTED' ? `按当前视图重新审阅：${spec.openLabel}` : spec.openLabel}</span>
        </Button>
        <TxStateLine t={t} spec={spec} />
      </div>
      {why !== null && t.state !== 'EXECUTED' ? (
        <p className="qp-why m-0" data-testid={`why-${spec.key}`}>
          {why}
        </p>
      ) : null}
      {pending !== null ? (
        <ConfirmWrite
          open
          tier={tier}
          title={spec.title}
          scopeKey={scopeKey}
          testId={`confirm-${spec.key}`}
          confirmLabel={spec.confirmLabel}
          riskAckText={spec.riskAck}
          reasonRequired={spec.reasonRequired}
          disabledReason={gate.reason ?? changed}
          inFlight={inFlight}
          result={result}
          requestKey={pending.requestKey}
          notice={
            notSent ? (
              <p className="qp-why" role="alert" data-testid="confirm-lock-error">
                {notSent}
              </p>
            ) : null
          }
          summary={spec.summary}
          onCancel={close}
          onDone={close}
          onConfirm={({ reason }) => void confirm(reason)}
        >
          <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" data-testid="confirm-pins">
            {spec.display(pending.params).map(([k, v]) => (
              <div key={k} className="contents">
                <dt className="font-mono text-xs text-[var(--fg-2)]">{k}</dt>
                <dd className="m-0 break-all font-mono" data-pin={k}>
                  {v}
                </dd>
              </div>
            ))}
          </dl>
        </ConfirmWrite>
      ) : null}
    </div>
  );
}

function TxStateLine({ t, spec }: { t: StepTx; spec: TxSpec }) {
  let text: string;
  switch (t.state) {
    case 'IDLE':
      text = '尚未发送';
      break;
    case 'CONFIRMING':
      text = '审阅中 · 请求键已冻结';
      break;
    case 'IN_FLIGHT':
      text = '已发送 · 等待执行应答（不会自动重试）';
      break;
    case 'EXECUTED':
      text = spec.executedText(t);
      break;
    case 'REJECTED':
      text = `被拒绝 · ${t.error ?? 'REJECTED'} · ${errorText(t.error)}`;
      break;
    case 'UNKNOWN':
      text = `结果未知（可能已生效）· 请求键 ${t.requestKey ?? '—'} · 回执坞自动查回执，确认前不得重发`;
      break;
  }
  return (
    <span className="text-[13px]" data-testid={`tx-state-${spec.key}`} data-state={t.state} role="status">
      {text}
    </span>
  );
}

const fmtNull = (v: unknown): string => (v === null || v === undefined ? 'null' : typeof v === 'string' ? v : wireJson(v));

function activeOpFor(w: WizardState, sid: string) {
  return w.activeOps.data?.items.find((o) => o.strategy_id === sid) ?? null;
}

// ------------------------------------------------------------------ ⑥ 登记

export function DeployTxStep({ w, draft }: { w: WizardState; draft: WizardDraft }) {
  const sid = draft.strategyId;
  const v = draft.validation;
  const check = draft.paramsCheck;
  let pins: Params | string;
  const exp = deployExpect(w.catalog, sid);
  if (v === null || !v.valid || v.configSha256 === null || check === null || check.paramsCanonical === null || check.paramsHash === null) {
    pins = '先完成 ⑤ 无副作用校验';
  } else if (w.facts.fullFp === null || !canSubmitDeploy(draft, w.facts.fullFp)) {
    pins = draft.stepTx.deploy.state === 'IDLE' || draft.stepTx.deploy.state === 'REJECTED' || draft.stepTx.deploy.state === 'CONFIRMING'
      ? '校验指纹与当前草稿不一致：请重新执行 ⑤ 校验'
      : '本步不可再次提交';
  } else if (exp.block !== null) {
    pins = exp.block;
  } else if (draft.mode === 'create' && w.cat !== null) {
    pins = `策略 ${sid} 已存在：请改用「登记新代次」`;
  } else if (draft.mode === 'deploy' && exp.latest === null) {
    pins = '策略目录中没有该策略的代次：无法钉住 expected_latest_generation';
  } else {
    try {
      pins = {
        strategy_id: sid,
        expected_latest_generation: exp.latest,
        spec: {
          wheel_sha256: draft.wheelSha256,
          entry_point: draft.entryPoint,
          env_id: draft.envId,
          params_hash: check.paramsHash,
          book_cfg_hash: v.configSha256,
        },
        params_canonical: check.paramsCanonical,
        book_config: bookConfigWire(draft.bookText),
        note: '',
      };
    } catch (err) {
      pins = err instanceof BookConfigError ? err.message : 'book_config 无法编码';
    }
  }
  const spec: TxSpec = {
    key: 'deploy',
    route: 'strat-deploy',
    title: draft.mode === 'create' ? `登记新策略 ${sid} 的首个代次` : `登记 ${sid} 的新代次`,
    openLabel: '登记新代次…',
    confirmLabel: '确认登记',
    icon: FilePlus2,
    pins,
    display: (p) => {
      const s = (p['spec'] ?? {}) as Params;
      return [
        ['strategy_id', fmtNull(p['strategy_id'])],
        ['expected_latest_generation', fmtNull(p['expected_latest_generation'])],
        ['spec.wheel_sha256', fmtNull(s['wheel_sha256'])],
        ['spec.entry_point', fmtNull(s['entry_point'])],
        ['spec.env_id', fmtNull(s['env_id'])],
        ['spec.params_hash', fmtNull(s['params_hash'])],
        ['spec.book_cfg_hash', fmtNull(s['book_cfg_hash'])],
        ['plan_hash', check?.planHash ?? '—'],
      ];
    },
    summary: (
      <div className="flex flex-col gap-1 text-[13px] text-[var(--fg-2)]">
        <p className="m-0">登记只写入新的 REGISTERED 代次：不激活、不启动；失败不会自动进入 ⑦。</p>
        <p className="m-0">原因将作为登记说明（note）写入。</p>
      </div>
    ),
    reasonRequired: true,
    withReason: (p, reason) => ({ ...p, note: reason ?? '' }),
    executedFields: (r) => ({ generation: typeof r?.['generation'] === 'string' ? (r['generation'] as VerStr) : null }),
    executedText: (t) => `已登记代次 #${t.generation ?? '—'}（REGISTERED，不等于已激活）`,
    resolveCommitted: () => {
      const g = (w.cat?.recent_generations ?? [])
        .filter(
          (x) =>
            x.wheel_sha256 === draft.wheelSha256 &&
            x.env_id === draft.envId &&
            x.entry_point === draft.entryPoint &&
            x.params_hash === check?.paramsHash &&
            x.book_cfg_hash === v?.configSha256,
        )
        .sort((a, b) => cmpDec(a.generation, b.generation))
        .at(-1);
      return g ? { generation: g.generation } : null;
    },
    refetch: [CATALOG_KEY, ...(w.generationsKey ? [w.generationsKey] : [])],
  };
  return (
    <TxPanel w={w} draft={draft} spec={spec}>
      <p className="m-0 text-[13px] text-[var(--fg-2)]">
        登记 = 写入新代次（strat_deploy）。登记成功后须等策略目录出现该代次，⑦ 激活才会解锁。
      </p>
    </TxPanel>
  );
}

// ------------------------------------------------------------------ ⑦ 激活

export function SwitchTxStep({ w, draft }: { w: WizardState; draft: WizardDraft }) {
  const sid = draft.strategyId;
  const gen = draft.stepTx.deploy.generation;
  const cat = w.cat;
  const op = activeOpFor(w, sid);
  let pins: Params | string;
  if (draft.stepTx.deploy.state !== 'EXECUTED' || gen === null) pins = '先完成 ⑥ 登记';
  else if (!w.catalogLive) pins = '策略目录未就绪或已过期：等待实时快照';
  else if (cat === null || !canSubmitSwitch(draft, cat, w.catalogLive)) {
    pins = draft.stepTx.switch.state === 'IDLE' || draft.stepTx.switch.state === 'REJECTED' || draft.stepTx.switch.state === 'CONFIRMING'
      ? `等待策略目录出现新代次 #${gen}`
      : '本步不可再次提交';
  } else if (op !== null) pins = `已有进行中的长动作 ${op.action} · ${op.phase}`;
  else if (cat.active_generation !== null && (cat.book_ver === null || cat.book_ver === undefined)) pins = '缺 book_ver，无法钉住版本（switch_cas）';
  else {
    pins = {
      strategy_id: sid,
      target_generation: gen,
      expected_active_generation: cat.active_generation,
      expected_book_ver: cat.book_ver ?? null,
    };
  }
  const spec: TxSpec = {
    key: 'switch',
    route: 'strat-switch',
    title: `激活 ${sid} 代次 #${gen ?? '—'}`,
    openLabel: '激活此代次…',
    confirmLabel: '确认激活此代次',
    icon: GitCompare,
    pins,
    display: (p) => Object.entries(p).map(([k, x]) => [k, fmtNull(x)] as const),
    summary: (
      <div className="flex flex-col gap-1 text-[13px] text-[var(--fg-2)]">
        <p className="m-0">运行中会封旧会话、撤旧单并核验终态后激活目标代次并派生新实例；版本钉不符时服务端拒绝（E_CONFLICT）。</p>
        <p className="m-0">E_CONFLICT 不“再试一次”：先刷新视图，超上限 / 持仓路由冲突须人工处理。</p>
      </div>
    ),
    riskAck: '我已核对当前激活代次与 book_ver：确认激活后新代次将接管该策略并可能立即派单。',
    reasonRequired: false,
    executedFields: (r) => ({ operationId: typeof r?.['operation_id'] === 'string' ? (r['operation_id'] as string) : null }),
    executedText: (t) => `已受理激活${t.operationId ? ` · 长动作 ${t.operationId}` : ''}（进度见策略详情运行区）`,
    resolveCommitted: () => ({}),
    refetch: [CATALOG_KEY, ACTIVE_OPS_KEY, ...(w.generationsKey ? [w.generationsKey] : [])],
  };
  return (
    <TxPanel w={w} draft={draft} spec={spec}>
      <p className="m-0 text-[13px] text-[var(--fg-2)]">
        当前激活代次 <code className="font-mono">{cat?.active_generation ?? '无'}</code> → 目标代次{' '}
        <code className="font-mono">{gen ?? '—'}</code> · book_ver <code className="font-mono">{cat?.book_ver ?? '—'}</code>
      </p>
    </TxPanel>
  );
}

// ------------------------------------------------------------------ ⑧ 启动

export function StartTxStep({ w, draft }: { w: WizardState; draft: WizardDraft }) {
  const sid = draft.strategyId;
  const gen = draft.stepTx.deploy.generation;
  const cat = w.cat;
  const op = activeOpFor(w, sid);
  const clock = useClock();
  const passed = passedSchedules(draft.paramsCheck?.summary ?? null, clock.webNowUs);
  let pins: Params | string;
  if (!canSubmitStart(draft)) {
    pins = draft.stepTx.switch.state !== 'EXECUTED' ? '先完成 ⑦ 激活' : '本步不可再次提交';
  } else if (!w.catalogLive || cat === null) pins = '策略目录未就绪或已过期：等待实时快照';
  else if (w.facts.alreadyRunning) pins = '期望已是 RUNNING：激活已派生新代次实例，无需再启动';
  else if (cat.active_generation !== gen) pins = `等待激活完成：策略目录当前激活代次为 #${cat.active_generation ?? '无'}`;
  else if (op !== null) pins = `已有进行中的长动作 ${op.action} · ${op.phase}`;
  else if (cat.desired_state === 'RUNNING') pins = '期望已是 RUNNING：无需启动';
  else if (cat.cleared === false) pins = '旧单未清（上次停止尚未核验清空）';
  else if (cat.desired_ver === undefined) pins = '缺少 desired_ver：无法钉住版本';
  else pins = { strategy_id: sid, generation: gen, expected_desired_ver: cat.desired_ver };

  const warning =
    passed.length > 0 ? (
      <p className="qp-why m-0 inline-flex items-center gap-2" role="status" data-testid="passed-trigger-warning">
        <UiIcon icon={CalendarClock} size={16} />
        <span>
          今日已过定点触发不补：{passed.map((s) => `${s.id} ${s.at}`).join('、')}
        </span>
      </p>
    ) : null;

  const spec: TxSpec = {
    key: 'start',
    route: 'strat-start',
    title: `启动 ${sid} 代次 #${gen ?? '—'}`,
    openLabel: '启动策略…',
    confirmLabel: '确认启动',
    icon: Play,
    pins,
    display: (p) => Object.entries(p).map(([k, x]) => [k, fmtNull(x)] as const),
    summary: (
      <div className="flex flex-col gap-1 text-[13px] text-[var(--fg-2)]">
        <p className="m-0">派生新实例并按激活代次运行；此刻之前的今日定点触发不补发。</p>
        {warning}
      </div>
    ),
    riskAck: '我已核对代次与 desired_ver：确认启动后该策略将开始派单（今日已过的定点触发不补发）。',
    reasonRequired: false,
    executedFields: (r) => ({ operationId: typeof r?.['operation_id'] === 'string' ? (r['operation_id'] as string) : null }),
    executedText: (t) => `已受理启动${t.operationId ? ` · 长动作 ${t.operationId}` : ''}`,
    resolveCommitted: () => ({}),
    refetch: [CATALOG_KEY, ACTIVE_OPS_KEY],
  };
  return (
    <TxPanel w={w} draft={draft} spec={spec}>
      <p className="m-0 text-[13px] text-[var(--fg-2)]">
        目标代次 <code className="font-mono">{gen ?? '—'}</code> · desired_ver <code className="font-mono">{cat?.desired_ver ?? '—'}</code> · 期望状态{' '}
        <code className="font-mono">{cat?.desired_state ?? '—'}</code>
      </p>
      {w.facts.alreadyRunning ? (
        <p className="m-0 text-[13px]" role="status" data-testid="already-running">
          激活已派生新代次实例：策略期望为 RUNNING，本步无需再启动。
        </p>
      ) : null}
      {warning}
    </TxPanel>
  );
}
