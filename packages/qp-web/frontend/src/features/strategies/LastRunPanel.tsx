import { DoorOpen, History, OctagonAlert, Square } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { ConfirmWrite } from '@/components/domain/ConfirmWrite';
import { Num } from '@/components/domain/Num';
import { StatusPill, type PillKind } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine, useLink } from '@/hooks/useRealtime';
import { receiptFeed } from '@/hooks/useReceipts';
import { cliResume, lastRunCandidates, type RestoreProgressRow, type RestoreRowState } from '@/lib/domain';
import { prevDec, type VerStr } from '@/lib/num';
import type { RealtimeEngine, ViewSlot } from '@/lib/realtime';
import {
  buildWriteContext,
  evaluateWriteGate,
  scheduleReceiptRecovery,
  submitWrite,
  type FrozenEnvelope,
  type SubmitWriteResult,
} from '@/lib/writes';
import type {
  OperationsData,
  RiskAndQueuesData,
  RuntimeInfoData,
  StrategyCatalogData,
  StrategySessionsData,
} from '@/types/wire';

import {
  executeSerialRestore,
  restoreSummary,
  startEnvelope,
  toRestoreItems,
  waitOperation,
  type RestoreItem,
  type StratStartParams,
} from './serialRestore';

const ROW_STATE_TEXT: Record<RestoreRowState, { kind: PillKind; text: string }> = {
  PENDING: { kind: 'DISABLED', text: '待发送' },
  SENDING: { kind: 'WARN', text: '发送中' },
  WAITING: { kind: 'WARN', text: '等待长动作' },
  SUCCEEDED: { kind: 'OK', text: 'SUCCEEDED' },
  FAILED: { kind: 'DANGER', text: '失败' },
  SKIPPED: { kind: 'DISABLED', text: '未发送' },
};

export interface LastRunPanelProps {
  readonly catalog: ViewSlot<StrategyCatalogData>;
  readonly sessions: ViewSlot<StrategySessionsData>;
  readonly ri: ViewSlot<RuntimeInfoData>;
  readonly rq: ViewSlot<RiskAndQueuesData>;
  readonly ops: ViewSlot<OperationsData>;
}

interface FrozenHello {
  readonly web_instance: string;
  readonly build_id: string;
}

interface Review {
  readonly items: readonly RestoreItem[];
  readonly envelopes: readonly FrozenEnvelope<StratStartParams>[];
  /** The qp-web instance the operator reviewed; every send must still target it. */
  readonly hello: FrozenHello;
}

/** L0 re-check against the live link before each item (the run may outlive an instance change or upgrade). */
function liveSendBlock(engine: RealtimeEngine, hello: FrozenHello, envelope: FrozenEnvelope<StratStartParams>): string | null {
  const now = engine.getLinkSnapshot();
  const nowCtx = buildWriteContext(now.meta);
  const frozen = envelope.body.ctx;
  if (
    now.writesLocked ||
    now.hello === null ||
    now.hello.web_instance !== hello.web_instance ||
    now.hello.build_id !== hello.build_id ||
    nowCtx === null ||
    nowCtx.env !== frozen.env ||
    nowCtx.execution_group !== frozen.execution_group ||
    nowCtx.db_id !== frozen.db_id ||
    nowCtx.boot_seq !== frozen.boot_seq
  ) {
    return '平台或控制台实例已变化：未发送';
  }
  const scopeKey = envelope.body.scope_key;
  const gate = evaluateWriteGate({
    action: 'strat-start',
    scopeKey,
    link: now,
    runtimeInfo: engine.getViewSnapshot<RuntimeInfoData>('runtime_info'),
    blockingReceipt: receiptFeed.ledger.blocking('strat-start', scopeKey),
  });
  return gate.reason === null ? null : `${gate.reason}：未发送`;
}

function sendWith(engine: RealtimeEngine, hello: FrozenHello) {
  return async (envelope: FrozenEnvelope<StratStartParams>): Promise<SubmitWriteResult> => {
    const res = await submitWrite({
      envelope,
      instance: {
        web_instance: hello.web_instance,
        build_id: hello.build_id,
        boot_seq: envelope.body.ctx.boot_seq,
      },
      ledger: receiptFeed.ledger,
      abortInFlightViews: () => engine.abortInFlightViews(),
    });
    receiptFeed.refresh();
    if (res.outcome === 'UNKNOWN') {
      scheduleReceiptRecovery(res.receipt, receiptFeed.ledger, { onProbe: () => receiptFeed.refresh() });
    }
    return res;
  };
}

/** “上次运行清单”: strategies that ran in boot N−1 with the same active generation, restored strictly one by one. */
export function LastRunPanel({ catalog, sessions, ri, rq, ops }: LastRunPanelProps) {
  const engine = useEngine();
  const link = useLink();
  const [review, setReview] = useState<Review | null>(null);
  const [rows, setRows] = useState<readonly RestoreProgressRow<RestoreItem>[] | null>(null);
  const [running, setRunning] = useState(false);
  const stopRef = useRef(false);
  const unmountedRef = useRef(false);

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
    };
  }, []);

  const boot: VerStr | null = ri.data?.boot_seq ?? link.meta?.exec.connected?.boot_seq ?? null;
  const { candidates, excluded } = useMemo(
    () => lastRunCandidates(catalog.data?.items ?? [], boot),
    [catalog.data, boot],
  );
  const { items, unpinned } = useMemo(() => toRestoreItems(candidates), [candidates]);

  if (candidates.length === 0 && excluded.length === 0 && rows === null) return null;

  const hardPauses = (rq.data?.pauses ?? []).filter((p) => p.state === 'ACTIVE' && p.kind !== 'MANUAL');
  const busyIds = new Set((ops.data?.items ?? []).map((o) => o.strategy_id).filter((s): s is string => s !== null));
  const busy = items.filter((i) => busyIds.has(i.strategy_id)).map((i) => i.strategy_id);
  const pending = items
    .map((i) => receiptFeed.ledger.blocking('strat-start', `STRATEGY:${i.strategy_id}`))
    .find((r) => r !== null);

  const gate = evaluateWriteGate({
    action: 'serial-restore',
    scopeKey: 'GLOBAL',
    link,
    runtimeInfo: ri,
    views: { strategy_catalog: catalog, strategy_sessions: sessions },
    requiredViews: ['strategy_catalog', 'strategy_sessions'],
    blockingReceipt: pending ?? null,
  });
  const block =
    (running ? '恢复正在进行中' : null) ??
    (items.length === 0 ? '没有可恢复的策略' : null) ??
    (hardPauses.length > 0 ? `需先在主机上解除 ${hardPauses.length} 条 SHUTDOWN/EMERGENCY 暂停` : null) ??
    (busy.length > 0 ? `已有进行中的长动作：${busy.join(', ')}` : null) ??
    gate.reason;

  const openReview = () => {
    const ctx = buildWriteContext(link.meta);
    const hello = link.hello;
    if (ctx === null || hello === null) return;
    // One request key per strategy, generated and frozen when the operator opens the review.
    setReview({
      items,
      envelopes: items.map((i) => startEnvelope(i, ctx)),
      hello: { web_instance: hello.web_instance, build_id: hello.build_id },
    });
  };

  const run = async (r: Review) => {
    setReview(null);
    setRunning(true);
    stopRef.current = false;
    const shouldStop = () => stopRef.current || unmountedRef.current;
    try {
      await executeSerialRestore(r.items, r.envelopes, {
        preflight: (env) => liveSendBlock(engine, r.hello, env),
        submit: sendWith(engine, r.hello),
        wait: (opId) => waitOperation(opId, { shouldAbort: () => unmountedRef.current }),
        onUpdate: (next) => {
          if (!unmountedRef.current) setRows(next);
        },
        shouldStop,
      });
    } finally {
      if (!unmountedRef.current) setRunning(false);
      engine.refetch(['strategy_catalog', 'strategy_sessions', 'operations?active_only=true']);
    }
  };

  const summary = rows ? restoreSummary(rows) : null;

  return (
    <section className="qp-panel-quiet" data-testid="last-run" aria-labelledby="last-run-title">
      <div className="qp-section-head">
        <h2 className="qp-section-title" id="last-run-title">
          <UiIcon icon={History} size={16} />
          <span>上次运行清单</span>
          <span className="qp-section-count">
            boot {boot ? prevDec(boot) : '—'} → {boot ?? '—'}
          </span>
        </h2>
        <Button
          variant="danger-outline"
          disabled={block !== null}
          aria-describedby={block !== null ? 'last-run-block' : undefined}
          data-testid="btn-serial-restore"
          onClick={openReview}
        >
          <UiIcon icon={DoorOpen} size={16} />
          <span>按清单逐个恢复…</span>
        </Button>
      </div>
      {block !== null ? (
        <p id="last-run-block" className="qp-why" role="status">
          {block}
        </p>
      ) : null}

      {items.length > 0 ? (
        <div className="qp-table-wrap">
          <table className="qp-table" aria-label="上次运行清单">
            <thead>
              <tr>
                <th scope="col">策略</th>
                <th scope="col" className="is-num">
                  代次
                </th>
                <th scope="col" className="is-num">
                  desired_ver
                </th>
                <th scope="col">上次退出</th>
              </tr>
            </thead>
            <tbody>
              {items.map((i) => (
                <tr key={i.strategy_id}>
                  <td className="font-mono font-semibold">{i.strategy_id}</td>
                  <td className="is-num">
                    #<Num value={i.generation} />
                  </td>
                  <td className="is-num">
                    <Num value={i.desired_ver} />
                  </td>
                  <td>
                    <StatusPill kind={i.prev_exit === 'CLEAN' ? 'DISABLED' : 'UNKNOWN'} text={i.prev_exit ?? '未记录'} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {excluded.length > 0 || unpinned.length > 0 ? (
        <p className="m-0 text-xs text-[var(--fg-2)]">
          不自动列入：
          {[...excluded.map((e) => `${e.strategy_id}（${e.why}）`), ...unpinned.map((s) => `${s}（缺少 desired_ver 或激活代次）`)].join('；')}
        </p>
      ) : null}

      {hardPauses.map((p) => (
        <CliCommandCard
          key={p.pause_id}
          title={`解除 ${p.kind} 暂停 ${p.pause_id}（仅限主机 CLI）`}
          command={cliResume(p)}
        />
      ))}

      {rows && summary ? (
        <div className="flex flex-col gap-2" data-testid="restore-progress">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="m-0 inline-flex items-center gap-2 font-semibold" role="status" data-testid="restore-summary" data-tone={summary.tone}>
              {summary.tone === 'failed' ? <UiIcon icon={OctagonAlert} size={16} /> : null}
              <span>{summary.text}</span>
            </p>
            {running ? (
              <Button size="sm" onClick={() => (stopRef.current = true)} data-testid="btn-restore-stop">
                <UiIcon icon={Square} size={14} />
                <span>停止后续（不影响已发送的）</span>
              </Button>
            ) : null}
          </div>
          <div className="qp-table-wrap">
            <table className="qp-table" aria-label="恢复进度">
              <thead>
                <tr>
                  <th scope="col" className="is-num">
                    序
                  </th>
                  <th scope="col">策略</th>
                  <th scope="col">状态</th>
                  <th scope="col">operation_id</th>
                  <th scope="col">原因</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r, idx) => {
                  const m = ROW_STATE_TEXT[r.state];
                  return (
                    <tr key={r.strategy_id} data-state={r.state}>
                      <td className="is-num">{idx + 1}</td>
                      <td className="font-mono">{r.strategy_id}</td>
                      <td>
                        <StatusPill kind={m.kind} text={m.text} />
                      </td>
                      <td className="font-mono text-xs">{r.operation_id ?? '—'}</td>
                      <td className="text-xs">{r.reason ?? '—'}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {review ? (
        <ConfirmWrite
          open
          tier="A"
          title={`按上次运行清单恢复 ${review.items.length} 个策略`}
          scopeKey={`STRATEGY:${review.items.map((i) => i.strategy_id).join(',')}`}
          testId="serial-restore-confirm"
          reasonRequired={false}
          disabledReason={block}
          confirmLabel={`逐个启动 ${review.items.length} 个策略`}
          riskAckText="逐个发送 strat_start：前一个长动作 SUCCEEDED 才发下一个，首个失败即停；页面关闭不续跑；今日已过的定点触发不补发。"
          summary={
            <p className="m-0 text-[13px] leading-5 text-[var(--fg-2)]">
              每项使用独立请求键（已冻结），按下表顺序串行执行；不会并发，也不会自动重试失败项。
            </p>
          }
          onCancel={() => setReview(null)}
          onConfirm={() => void run(review)}
        >
          <div className="max-h-[40vh] overflow-y-auto rounded-[3px] border border-[var(--line)]" data-testid="serial-restore-list">
            <table className="qp-table" aria-label="待恢复策略">
              <thead>
                <tr>
                  <th scope="col" className="is-num">
                    序
                  </th>
                  <th scope="col">策略</th>
                  <th scope="col" className="is-num">
                    代次
                  </th>
                  <th scope="col" className="is-num">
                    desired_ver
                  </th>
                  <th scope="col">请求键</th>
                </tr>
              </thead>
              <tbody>
                {review.items.map((i, idx) => (
                  <tr key={i.strategy_id}>
                    <td className="is-num">{idx + 1}</td>
                    <td className="font-mono">{i.strategy_id}</td>
                    <td className="is-num">
                      #<Num value={i.generation} />
                    </td>
                    <td className="is-num">
                      <Num value={i.desired_ver} />
                    </td>
                    <td className="font-mono text-xs">{review.envelopes[idx]?.body.request_key.slice(0, 16)}…</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </ConfirmWrite>
      ) : null}
    </section>
  );
}
