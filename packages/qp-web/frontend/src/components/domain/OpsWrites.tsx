// Operations write entries (§4.6 / §4.7): each action is a gated entry button plus a wired ConfirmWrite that owns
// the whole freeze → submit → classify pipeline; results and UNKNOWN recovery land in the ReceiptDock.
// Shared by /control, /accounts(/:id) and /modules. CLI-only actions never appear here (see CliCommandCard).

import { CirclePause, Power, RotateCw, Snowflake, Undo2 } from 'lucide-react';
import { useState, type ReactNode } from 'react';

import { useEngine, useView } from '@/hooks/useRealtime';
import { useWriteGate } from '@/hooks/useWriteGate';
import type { ViewSlot } from '@/lib/realtime';
import { classifyWriteTier, type SubmitWriteResult } from '@/lib/writes';
import type { DataSubscribersData, OperationsData, RiskAndQueuesData, RuntimeInfoData } from '@/types/wire';

import { ConfirmWrite } from './ConfirmWrite';
import { DataRestartImpact } from './DataRestartImpact';
import { WriteButton, type WriteButtonGate } from './WriteButton';

type Views = Readonly<Record<string, ViewSlot | undefined>>;

const PAUSE_PRESETS = ['operator-pause', 'risk-check', 'investigate'] as const;
const SHUTDOWN_PRESETS = ['eod', 'maintenance', 'operator-shutdown'] as const;
const ABORT_PRESETS = ['abort-shutdown', 'operator-cancel'] as const;
const RESTART_PRESETS = ['data-stall', 'source-gap', 'operator-restart'] as const;

/** Slots GLOBAL pause / shutdown / shutdown-abort need live besides runtime_info (§4.6 Tier B). */
export function useSafetyViews(): Views {
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const ops = useView<OperationsData>('operations');
  return { risk_and_queues: rq, operations: ops };
}

/** First refusal wins: the §4.6 gate, then the action's own CAS precondition. */
function combine(gate: WriteButtonGate, precondition: string | null): WriteButtonGate {
  if (!gate.enabled) return gate;
  return precondition === null ? gate : { enabled: false, reason: precondition };
}

function scopeTitle(scopeKey: string): string {
  if (scopeKey === 'GLOBAL') return '全局';
  if (scopeKey.startsWith('ACCOUNT:')) return `账户 ${scopeKey.slice('ACCOUNT:'.length)}`;
  return scopeKey;
}

function Summary({ children }: { children: ReactNode }) {
  return <div className="flex flex-col gap-1 text-[13px] leading-5 text-[var(--fg-2)]">{children}</div>;
}

function Pinned({ rows }: { rows: readonly (readonly [string, string])[] }) {
  return (
    <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" data-testid="confirm-pins">
      {rows.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="font-mono text-xs text-[var(--fg-2)]">{k}</dt>
          <dd className="m-0 font-mono" data-pin={k}>
            {v}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function useRefetchOnExecuted(keys: readonly string[]): (res: SubmitWriteResult) => void {
  const engine = useEngine();
  return (res) => {
    if (res.outcome === 'EXECUTED') engine.refetch(keys);
  };
}

// ---------------------------------------------------------------- pause (GLOBAL = Tier B, ACCOUNT = Tier C)

export function PauseDialog({ scopeKey, views, onClose }: { scopeKey: string; views?: Views; onClose: () => void }) {
  const [cancelOpen, setCancelOpen] = useState(false);
  const onSettled = useRefetchOnExecuted(['risk_and_queues', 'account_gates']);
  const tier = classifyWriteTier('pause', scopeKey);
  const global = scopeKey === 'GLOBAL';
  return (
    <ConfirmWrite
      open
      tier={tier}
      title={`新建暂停 · ${scopeTitle(scopeKey)}`}
      scopeKey={scopeKey}
      testId="confirm-pause"
      reasonRequired
      reasonPresets={PAUSE_PRESETS}
      confirmLabel={global ? '确认全局暂停' : '确认暂停'}
      summary={
        <Summary>
          <p className="m-0">
            {global
              ? '全局暂停：所有账户、所有策略停止派发新目标与新单；已有挂单按下方选项处理。'
              : '只暂停这一账户的新目标与新单；其他账户不受影响。'}
          </p>
          <p className="m-0">解除 MANUAL 暂停须在网页走开门双锁预览，或用主机 CLI。</p>
        </Summary>
      }
      write={{
        route: 'pause',
        params: (reason) => ({ cancel_open: cancelOpen, reason: reason ?? '' }),
        views,
        cancelOpen,
        onSettled,
      }}
      onCancel={onClose}
    >
      <label className="qp-ack-box">
        <input
          type="checkbox"
          checked={cancelOpen}
          data-testid="pause-cancel-open"
          onChange={(e) => setCancelOpen(e.currentTarget.checked)}
        />
        <span>同时撤销该范围已有挂单（cancel_open；需 qp-exec 声明 pause_cancel_open 能力）</span>
      </label>
    </ConfirmWrite>
  );
}

export function PauseAction({
  scopeKey,
  label = '新建暂停…',
  views,
  testId = 'write-pause',
}: {
  scopeKey: string;
  label?: string;
  views?: Views;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const gate = useWriteGate({ action: 'pause', scopeKey, views });
  return (
    <>
      <WriteButton label={label} icon={CirclePause} gate={gate} onClick={() => setOpen(true)} testId={testId} />
      {open ? <PauseDialog scopeKey={scopeKey} {...(views ? { views } : {})} onClose={() => setOpen(false)} /> : null}
    </>
  );
}

// ---------------------------------------------------------------- freeze (ACCOUNT, Tier C, reason=OPERATOR)

export function FreezeDialog({ accountId, onClose }: { accountId: string; onClose: () => void }) {
  const onSettled = useRefetchOnExecuted(['barriers', 'account_gates']);
  const scopeKey = `ACCOUNT:${accountId}`;
  return (
    <ConfirmWrite
      open
      tier="C"
      title={`冻结账户 ${accountId}`}
      scopeKey={scopeKey}
      testId="confirm-freeze"
      reasonRequired={false}
      confirmLabel="确认冻结"
      summary={
        <Summary>
          <p className="m-0">立即在该账户建立 OPERATOR 屏障并关闭新单门（不带证据）。</p>
          <p className="m-0">冻结只能关门：解除须经主机 CLI 凭柜台证据关闭屏障，网页不提供解冻。</p>
        </Summary>
      }
      write={{
        route: 'freeze',
        params: () => ({ account_id: accountId, reason: 'OPERATOR' }),
        onSettled,
      }}
      onCancel={onClose}
    >
      <Pinned rows={[['account_id', accountId], ['reason', 'OPERATOR']]} />
    </ConfirmWrite>
  );
}

export function FreezeAction({
  accountId,
  label = '冻结账户…',
  testId = 'write-freeze',
}: {
  accountId: string | null;
  label?: string;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const gate = useWriteGate({ action: 'freeze', scopeKey: accountId === null ? 'GLOBAL' : `ACCOUNT:${accountId}` });
  const shown = accountId === null ? { enabled: false, reason: '冻结须先选择具体账户（不支持全局冻结）' } : gate;
  return (
    <>
      <WriteButton label={label} icon={Snowflake} gate={shown} onClick={() => setOpen(true)} testId={testId} />
      {open && accountId !== null ? <FreezeDialog accountId={accountId} onClose={() => setOpen(false)} /> : null}
    </>
  );
}

// ---------------------------------------------------------------- shutdown (GLOBAL, Tier B; drained only)

export function ShutdownAction({ views }: { views: Views }) {
  const [open, setOpen] = useState(false);
  const gate = useWriteGate({ action: 'shutdown', scopeKey: 'GLOBAL', views });
  const onSettled = useRefetchOnExecuted(['runtime_info', 'operations', 'risk_and_queues']);
  return (
    <>
      <WriteButton label="停机（排空）…" icon={Power} danger gate={gate} onClick={() => setOpen(true)} testId="write-shutdown" />
      {open ? (
        <ConfirmWrite
          open
          tier="B"
          title="停机 · 排空后执行根自停"
          scopeKey="GLOBAL"
          testId="confirm-shutdown"
          reasonPresets={SHUTDOWN_PRESETS}
          confirmLabel="确认停机"
          summary={
            <Summary>
              <p className="m-0">
                进入 DRAINING：写入 SHUTDOWN 暂停、撤销全部挂单并核验清空后执行根自停；策略不会自动恢复。
              </p>
              <p className="m-0">只提供排空停机（qp-exec 没有强制停机动作）；DRAINING 期间可中止停机。</p>
            </Summary>
          }
          write={{ route: 'shutdown', params: (reason) => ({ reason: reason ?? '' }), views, onSettled }}
          onCancel={() => setOpen(false)}
        />
      ) : null}
    </>
  );
}

// ---------------------------------------------------------------- shutdown-abort (GLOBAL, Tier B; DRAINING only)

function shutdownAttempt(ri: ViewSlot<RuntimeInfoData>): string | null {
  return ri.data?.lifecycle.shutdown_attempt ?? null;
}

export function ShutdownAbortAction({ views }: { views: Views }) {
  const ri = useView<RuntimeInfoData>('runtime_info');
  const [pinned, setPinned] = useState<string | null>(null);
  const gate = useWriteGate({ action: 'shutdown-abort', scopeKey: 'GLOBAL', views });
  const onSettled = useRefetchOnExecuted(['runtime_info', 'operations', 'risk_and_queues']);
  const attempt = shutdownAttempt(ri);
  const shown = combine(gate, attempt === null ? '运行信息缺少 shutdown_attempt：无法钉住停机轮次' : null);
  const changed = pinned !== null && attempt !== pinned ? '停机轮次已变化，请取消后重新审阅' : null;
  return (
    <>
      <WriteButton label="中止停机…" icon={Undo2} gate={shown} onClick={() => setPinned(attempt)} testId="write-shutdown-abort" />
      {pinned !== null ? (
        <ConfirmWrite
          open
          tier="B"
          title={`中止停机 · 第 ${pinned} 轮`}
          scopeKey="GLOBAL"
          testId="confirm-shutdown-abort"
          reasonPresets={ABORT_PRESETS}
          confirmLabel="确认中止停机"
          disabledReason={changed}
          summary={
            <Summary>
              <p className="m-0">仅在 DRAINING 有效：平台回到 RUNNING；SHUTDOWN 暂停保留，需另行解除（主机 CLI）。</p>
            </Summary>
          }
          write={{
            route: 'shutdown-abort',
            params: (reason) => ({ shutdown_attempt: pinned, reason: reason ?? '' }),
            views,
            onSettled,
          }}
          onCancel={() => setPinned(null)}
        >
          <Pinned rows={[['shutdown_attempt', pinned]]} />
        </ConfirmWrite>
      ) : null}
    </>
  );
}

// ---------------------------------------------------------------- data-restart (GLOBAL, Tier B; CAS on run_id)

const DATA_RESTART_VIEWS = ['runtime_info'] as const;

export function DataRestartAction({ testId = 'write-data-restart' }: { testId?: string }) {
  const ri = useView<RuntimeInfoData>('runtime_info');
  const subs = useView<DataSubscribersData>('data_subscribers');
  const [pinned, setPinned] = useState<string | null>(null);
  const gate = useWriteGate({ action: 'data-restart', scopeKey: 'GLOBAL', requiredViews: DATA_RESTART_VIEWS });
  const onSettled = useRefetchOnExecuted(['runtime_info']);
  const runId = ri.data?.data.run_id ?? null;
  const shown = combine(gate, runId === null ? 'qp-data 没有运行实例 run_id：无法钉住重启对象' : null);
  const changed = pinned !== null && runId !== pinned ? 'qp-data run_id 已变化，请取消后重新审阅' : null;
  return (
    <>
      <WriteButton label="重启 qp-data…" icon={RotateCw} gate={shown} onClick={() => setPinned(runId)} testId={testId} />
      {pinned !== null ? (
        <ConfirmWrite
          open
          tier="B"
          title="重启 qp-data"
          scopeKey="GLOBAL"
          testId="confirm-data-restart"
          reasonPresets={RESTART_PRESETS}
          confirmLabel="确认重启 qp-data"
          disabledReason={changed}
          summary={
            <Summary>
              <p className="m-0">按 run_id 重启行情进程；重启期间行情中断，依赖行情的派单会暂缓直到恢复。</p>
              <DataRestartImpact items={subs.data?.items ?? null} more={subs.data?.next_cursor != null} stale={subs.stale} />
            </Summary>
          }
          write={{
            route: 'data-restart',
            params: (reason) => ({ run_id: pinned, reason: reason ?? '' }),
            requiredViews: DATA_RESTART_VIEWS,
            onSettled,
          }}
          onCancel={() => setPinned(null)}
        >
          <Pinned rows={[['run_id', pinned]]} />
        </ConfirmWrite>
      ) : null}
    </>
  );
}
