import { useState, type ReactNode } from 'react';

import { ConfirmWrite } from '@/components/domain/ConfirmWrite';
import { useEngine, useLink } from '@/hooks/useRealtime';
import { receiptFeed, useReceipts } from '@/hooks/useReceipts';
import type { VerStr } from '@/lib/num';
import {
  evaluateWriteGate,
  newRequestKey,
  type GatedAction,
  type WriteRoutePath,
  type WriteTier,
} from '@/lib/writes';
import type { GenerationSummaryRow } from '@/types/wire';

import { sendStrategyWrite, type StrategyWriteResult } from './strategyWrites';
import type { StrategyDetailData } from './useStrategyDetail';

export type StratActionKind = 'start' | 'stop' | 'restart' | 'switch' | 'pause';

const ROUTE: Record<StratActionKind, WriteRoutePath & GatedAction> = {
  start: 'strat-start',
  stop: 'strat-stop',
  restart: 'strat-restart',
  switch: 'strat-switch',
  pause: 'pause',
};

export interface ActionGate {
  readonly enabled: boolean;
  readonly reason: string | null;
  readonly tier: WriteTier;
  readonly lifecycleNote: string | null;
}

type Pins = Readonly<Record<string, VerStr | string | null>>;

/** Exact CAS pins taken from the rows the operator is looking at; `string` = why the action cannot be pinned. */
export function actionPins(kind: StratActionKind, d: StrategyDetailData, target?: GenerationSummaryRow | null): Pins | string {
  const cat = d.cat;
  if (cat === null) return '策略目录未就绪：无法钉住版本';
  if (kind === 'pause') return { strategy_id: d.sid };
  if (kind === 'switch') {
    if (!target) return '未选择目标代次';
    if (target.state !== 'REGISTERED') return `只能激活 REGISTERED 代次（#${target.generation} 为 ${target.state}）`;
    if (cat.active_generation !== null && (cat.book_ver === null || cat.book_ver === undefined)) {
      return '缺 book_ver，无法钉住版本（switch_cas）';
    }
    return {
      strategy_id: d.sid,
      target_generation: target.generation,
      expected_active_generation: cat.active_generation,
      expected_book_ver: cat.book_ver ?? null,
    };
  }
  if (cat.active_generation === null) return '没有激活代次（先激活一个代次）';
  if (cat.desired_ver === undefined) return '缺少 desired_ver：无法钉住版本';
  if (kind === 'start') {
    if (cat.desired_state === 'RUNNING') return '期望已是 RUNNING（如需重新拉起请用「重启」）';
    if (cat.cleared === false) return '旧单未清（上次停止尚未核验清空）';
    return { strategy_id: d.sid, generation: cat.active_generation, expected_desired_ver: cat.desired_ver };
  }
  if (cat.desired_state !== 'RUNNING') return '期望非 RUNNING：无需停止或重启';
  const runId = d.ses?.process.run_id ?? null;
  if (runId === null) return '没有运行实例 run_id';
  return { strategy_id: d.sid, generation: cat.active_generation, expected_desired_ver: cat.desired_ver, run_id: runId };
}

function samePins(a: Pins, b: Pins): boolean {
  const ka = Object.keys(a);
  return ka.length === Object.keys(b).length && ka.every((k) => a[k] === b[k]);
}

interface Pending {
  readonly kind: StratActionKind;
  readonly requestKey: string;
  readonly target: GenerationSummaryRow | null;
  readonly pins: Pins;
}

const TITLE: Record<StratActionKind, (sid: string, t: GenerationSummaryRow | null) => string> = {
  start: (sid) => `启动策略 ${sid}`,
  stop: (sid) => `停止策略 ${sid}`,
  restart: (sid) => `重启策略 ${sid}`,
  switch: (sid, t) => `切代：激活 ${sid} 代次 #${t?.generation ?? '—'}`,
  pause: (sid) => `暂停策略 ${sid}`,
};

const CONFIRM: Record<StratActionKind, string> = {
  start: '确认启动',
  stop: '确认停止',
  restart: '确认重启',
  switch: '确认激活此代次',
  pause: '确认暂停',
};

const NOTE: Record<StratActionKind, string> = {
  start: '派生新实例并按激活代次运行；今日已过的定点触发不补发。',
  stop: 'FENCE → CANCEL → VERIFY：只撤本策略挂单，同账户其他策略不受影响。',
  restart: 'FENCE → CANCEL → VERIFY → SPAWN；VERIFY 未收敛则以 FAILED(NOT_CLEARED) 结束，不派生新实例。',
  switch: '运行中会封旧会话、撤旧单并核验终态后激活目标代次并派生新实例；版本钉不符时服务端拒绝（E_CONFLICT）。',
  pause: '仅暂停 STRATEGY 范围的新目标与新单（cancel_open=false，不撤已有挂单）；解除 MANUAL 暂停须走 Tier A 双锁预览。',
};

const RISK_ACK: Partial<Record<StratActionKind, string>> = {
  start: '我已核对代次与 desired_ver：确认启动后该策略将恢复派单（今日已过的定点触发不补发）。',
  switch: '我已核对当前激活代次与 book_ver：确认切代后新代次将接管该策略并可能立即派单。',
};

export interface StrategyActions {
  readonly gate: (kind: StratActionKind, target?: GenerationSummaryRow | null) => ActionGate;
  readonly open: (kind: StratActionKind, target?: GenerationSummaryRow | null) => void;
  readonly dialog: ReactNode;
  readonly result: StrategyWriteResult | null;
}

export function useStrategyActions(d: StrategyDetailData): StrategyActions {
  const engine = useEngine();
  const link = useLink();
  useReceipts();
  const [pending, setPending] = useState<Pending | null>(null);
  const [inFlight, setInFlight] = useState(false);
  const [result, setResult] = useState<StrategyWriteResult | null>(null);

  const gate = (kind: StratActionKind, target?: GenerationSummaryRow | null): ActionGate => {
    const route = ROUTE[kind];
    const g = evaluateWriteGate({
      action: route,
      scopeKey: d.scopeKey,
      link,
      runtimeInfo: d.ri,
      views: { [d.keys.catalog]: d.catalog, strategy_sessions: d.sessions },
      requiredViews: kind === 'pause' ? [] : [d.keys.catalog, 'strategy_sessions'],
      blockingReceipt: receiptFeed.ledger.blocking(route, d.scopeKey),
    });
    if (!g.enabled) return { enabled: false, reason: g.reason, tier: g.tier, lifecycleNote: g.lifecycleNote };
    if (kind !== 'pause' && d.activeOp !== null) {
      return { enabled: false, reason: `已有进行中的长动作 ${d.activeOp.action} · ${d.activeOp.phase}`, tier: g.tier, lifecycleNote: null };
    }
    const pins = actionPins(kind, d, target);
    if (typeof pins === 'string') return { enabled: false, reason: pins, tier: g.tier, lifecycleNote: null };
    return { enabled: true, reason: null, tier: g.tier, lifecycleNote: g.lifecycleNote };
  };

  const open = (kind: StratActionKind, target: GenerationSummaryRow | null = null) => {
    const pins = actionPins(kind, d, target);
    if (typeof pins === 'string') return;
    // The request key is generated and frozen when the review opens; it is never reused.
    setPending({ kind, requestKey: newRequestKey(), target, pins });
  };

  let dialog: ReactNode = null;
  if (pending) {
    const { kind, target, pins, requestKey } = pending;
    const g = gate(kind, target);
    const now = actionPins(kind, d, target);
    const changed = typeof now === 'string' || !samePins(now, pins) ? '对象版本已变化，请取消后重新审阅' : null;
    const title = TITLE[kind](d.sid, target);
    dialog = (
      <ConfirmWrite
        open
        tier={g.tier}
        title={title}
        scopeKey={d.scopeKey}
        testId={`confirm-${kind}`}
        reasonRequired={kind === 'pause'}
        reasonPresets={kind === 'pause' ? ['operator-pause', 'risk-check', 'investigate'] : []}
        riskAckText={RISK_ACK[kind]}
        confirmLabel={CONFIRM[kind]}
        disabledReason={g.reason ?? changed}
        inFlight={inFlight}
        summary={
          <div className="flex flex-col gap-1 text-[13px] text-[var(--fg-2)]">
            <p className="m-0">{NOTE[kind]}</p>
            {g.lifecycleNote ? <p className="m-0">{g.lifecycleNote}</p> : null}
          </div>
        }
        onCancel={() => setPending(null)}
        onConfirm={({ reason }) => {
          setInFlight(true);
          const params = kind === 'pause' ? { cancel_open: false, reason: reason ?? '' } : pins;
          void sendStrategyWrite(engine, link, title, { route: ROUTE[kind], scopeKey: d.scopeKey, params, requestKey })
            .then((res) => {
              setResult(res);
              if (res.outcome === 'EXECUTED') {
                engine.refetch([d.keys.catalog, 'strategy_sessions', 'operations?active_only=true', 'risk_and_queues']);
              }
            })
            .finally(() => {
              setInFlight(false);
              setPending(null);
            });
        }}
      >
        <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" data-testid="confirm-pins">
          {Object.entries(kind === 'pause' ? { ...pins, cancel_open: 'false' } : pins).map(([k, v]) => (
            <div key={k} className="contents">
              <dt className="font-mono text-xs text-[var(--fg-2)]">{k}</dt>
              <dd className="m-0 font-mono" data-pin={k}>
                {v ?? 'null'}
              </dd>
            </div>
          ))}
          <dt className="font-mono text-xs text-[var(--fg-2)]">request_key</dt>
          <dd className="m-0 font-mono text-xs" data-pin="request_key">
            {requestKey}
          </dd>
        </dl>
      </ConfirmWrite>
    );
  }

  return { gate, open, dialog, result };
}
