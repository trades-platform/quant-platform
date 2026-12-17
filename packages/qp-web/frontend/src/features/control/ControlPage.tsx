import type { ColumnDef } from '@tanstack/react-table';
import {
  CirclePause,
  Hammer,
  ListTodo,
  Power,
  RefreshCw,
  ScrollText,
  ShieldAlert,
  SquareTerminal,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';

import { BarrierTable, isOpenBarrier } from '@/components/domain/BarrierTable';
import { CursorPager } from '@/components/domain/CursorPager';
import { DataTable } from '@/components/domain/DataTable';
import { EnvBuildTimeline } from '@/components/domain/EnvBuildTimeline';
import { KeyValueList } from '@/components/domain/KeyValueList';
import { LogViewer } from '@/components/domain/LogViewer';
import { Num } from '@/components/domain/Num';
import {
  DataRestartAction,
  FreezeAction,
  PauseAction,
  ShutdownAbortAction,
  ShutdownAction,
  useSafetyViews,
} from '@/components/domain/OpsWrites';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { PauseTable } from '@/components/domain/PauseTable';
import { LIFECYCLE_STEPS, LONG_OP_PHASES, PhaseSteps } from '@/components/domain/PhaseSteps';
import { ScopeBadge } from '@/components/domain/ScopeBadge';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Button } from '@/components/ui/Button';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/Collapsible';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import { ResumeManualDialog, type ResumeManualPause } from '@/features/resume-manual';
import { useCursorPages } from '@/hooks/useCursorPages';
import { useEngine, useView } from '@/hooks/useRealtime';
import { getJson, viewKey } from '@/lib/api';
import { cmpDec, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type {
  AccountGatesData,
  AuditEntryRow,
  AuditTailData,
  BarriersData,
  DeployJobsResponse,
  DeployJobView,
  EnvRefsData,
  LongOperationRow,
  OperationsData,
  RiskAndQueuesData,
  RuntimeInfoData,
} from '@/types/wire';

const ts = (us: string | null | undefined) => <span className="qp-ts">{fmtTsUs(us ?? null)}</span>;

// ---------------------------------------------------------------- pauses, barriers, shutdown

/**
 * New pause / freeze entry: the operator names the object first (GLOBAL → Tier B pause; an account → Tier C
 * pause or freeze), so the confirm dialog always echoes an explicit scope_key.
 */
function PauseWriteBar() {
  const gates = useView<AccountGatesData>('account_gates');
  const safety = useSafetyViews();
  const accounts = (gates.data?.items ?? []).map((g) => g.account_id);
  const [target, setTarget] = useState('GLOBAL');
  const scopeKey = target === 'GLOBAL' ? 'GLOBAL' : `ACCOUNT:${target}`;
  return (
    <span className="qp-write-scope" data-testid="pause-write-bar">
      <label className="inline-flex items-center gap-2 text-xs text-[var(--fg-2)]">
        <span>对象</span>
        <NativeSelect value={target} aria-label="暂停/冻结对象" onChange={(e) => setTarget(e.currentTarget.value)}>
          <option value="GLOBAL">全局（GLOBAL）</option>
          {accounts.map((a) => (
            <option key={a} value={a}>
              账户 {a}
            </option>
          ))}
        </NativeSelect>
      </label>
      <PauseAction scopeKey={scopeKey} views={safety} />
      <FreezeAction accountId={target === 'GLOBAL' ? null : target} />
    </span>
  );
}

function PausesSection({ onResume }: { onResume: (pause: ResumeManualPause) => void }) {
  const slot = useView<RiskAndQueuesData>('risk_and_queues');
  const pauses = useMemo(
    () =>
      (slot.data?.pauses ?? [])
        .slice()
        .sort((a, b) => (a.state === b.state ? cmpDec(b.created_us, a.created_us) : a.state === 'ACTIVE' ? -1 : 1)),
    [slot.data],
  );
  const frame = useViewFrame(slot, { isEmpty: pauses.length === 0 });
  const active = pauses.filter((p) => p.state === 'ACTIVE').length;
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="pauses"
      title={
        <>
          <UiIcon icon={CirclePause} size={16} />
          <span>暂停登记册</span>
          <span className="qp-section-count">{active} 生效</span>
        </>
      }
      actions={<PauseWriteBar />}
      emptyText="当前没有任何暂停记录"
    >
      <PauseTable rows={pauses} stale={frameIsStale(frame.state)} label="暂停登记册" onResume={onResume} />
      <p className="qp-note-line">MANUAL 暂停可在网页预览影响后解除（开门，需双锁复验）；SHUTDOWN / EMERGENCY 只能经主机 CLI 解除。</p>
    </ViewFrame>
  );
}

function BarriersSection() {
  const slot = useView<BarriersData>('barriers');
  const rows = slot.data?.barriers ?? [];
  const frame = useViewFrame(slot, { isEmpty: rows.length === 0 });
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="barriers"
      title={
        <>
          <UiIcon icon={ShieldAlert} size={16} />
          <span>屏障</span>
          <span className="qp-section-count">{rows.filter(isOpenBarrier).length} 未闭</span>
        </>
      }
      emptyText="当前没有屏障"
    >
      <BarrierTable rows={rows} stale={frameIsStale(frame.state)} label="全部屏障" />
      <p className="qp-note-line">屏障只能经主机 CLI 凭柜台证据关闭；各账户详情页给出对应命令。</p>
    </ViewFrame>
  );
}

function ShutdownSection() {
  const slot = useView<RuntimeInfoData>('runtime_info');
  const safety = useSafetyViews();
  const frame = useViewFrame(slot);
  const life = slot.data?.lifecycle;
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="shutdown"
      title={
        <>
          <UiIcon icon={Power} size={16} />
          <span>停机与生命周期</span>
        </>
      }
      actions={
        <span className="qp-action-row">
          <ShutdownAction views={safety} />
          <ShutdownAbortAction views={safety} />
          <DataRestartAction />
        </span>
      }
    >
      {life ? (
        <>
          <PhaseSteps steps={LIFECYCLE_STEPS} current={life.state} label="执行根生命周期" />
          <KeyValueList
            rows={[
              ['生命周期', <code>{life.state}</code>],
              ['停机轮次', <Num value={life.shutdown_attempt} />],
              ['阶段', life.phase],
              ['剩余挂单', <Num value={life.open_orders_left} />],
              ['qp-data run_id', slot.data?.data.run_id ? <code>{slot.data.data.run_id}</code> : null],
            ]}
          />
          <p className="qp-note-line">
            停机：排空后执行根自停，策略不会自动恢复；中止停机仅在 DRAINING 可用，回到 RUNNING 后 SHUTDOWN 暂停保留。
          </p>
        </>
      ) : null}
    </ViewFrame>
  );
}

// ---------------------------------------------------------------- long operations

export function LongOpState({ state }: { state: string }) {
  if (state === 'SUCCEEDED') return <StatusDot tone="ok" text="SUCCEEDED" />;
  if (state === 'FAILED') return <StatusPill kind="DANGER" text="FAILED" />;
  if (state === 'CANCELLED') return <StatusDot tone="muted" text="CANCELLED" />;
  return <StatusPill kind="WARN" text={state} />;
}

function OperationItem({ op }: { op: LongOperationRow }) {
  const steps = LONG_OP_PHASES[op.action] ?? [];
  const done = op.state === 'SUCCEEDED';
  return (
    <li className="qp-op-item" data-op-state={op.state}>
      <div className="qp-op-head">
        <code className="qp-strong">{op.action}</code>
        <ScopeBadge scopeKey={op.scope_key} />
        <LongOpState state={op.state} />
        {op.reason ? <span className="qp-code-text">{op.reason}</span> : null}
        <span className="qp-op-meta">
          {op.operation_id} · 创建 {fmtTsUs(op.created_us)} · 更新 {fmtTsUs(op.updated_us)}
          {op.finished_us ? ` · 结束 ${fmtTsUs(op.finished_us)}` : ''}
        </span>
      </div>
      <PhaseSteps steps={steps} current={done ? null : op.phase} complete={done} failed={op.state === 'FAILED'} label={`${op.action} 阶段`} />
    </li>
  );
}

function OperationsSection() {
  const slot = useView<OperationsData>('operations');
  const ops = useMemo(
    () =>
      (slot.data?.items ?? [])
        .slice()
        .sort((a, b) => {
          const ra = a.state === 'RUNNING' || a.state === 'PENDING' ? 0 : 1;
          const rb = b.state === 'RUNNING' || b.state === 'PENDING' ? 0 : 1;
          return ra - rb || cmpDec(b.updated_us, a.updated_us);
        }),
    [slot.data],
  );
  const frame = useViewFrame(slot, { isEmpty: ops.length === 0 });
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="operations"
      title={
        <>
          <UiIcon icon={ListTodo} size={16} />
          <span>长动作</span>
          <span className="qp-section-count">{ops.filter((o) => o.state === 'RUNNING' || o.state === 'PENDING').length} 进行中</span>
        </>
      }
      emptyText="当前没有长动作记录"
    >
      <ol className="qp-op-list">
        {ops.map((op) => (
          <OperationItem key={op.operation_id} op={op} />
        ))}
      </ol>
    </ViewFrame>
  );
}

// ---------------------------------------------------------------- audit tail

function ResultCell({ code }: { code: string }) {
  return code === 'OK' || code === 'ACCEPTED' ? <StatusDot tone="ok" text={code} /> : <StatusPill kind="DANGER" text={code} />;
}

export const AUDIT_COLUMNS: ColumnDef<AuditEntryRow, unknown>[] = [
  {
    accessorKey: 'audit_id',
    header: 'audit_id',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.audit_id} />,
  },
  { accessorKey: 'ts_us', header: '时间', sortingFn: decSortingFn, cell: (c) => ts(c.row.original.ts_us) },
  { accessorKey: 'action', header: '动作', cell: (c) => <code className="qp-strong">{c.row.original.action}</code> },
  { accessorKey: 'scope_key', header: '范围', cell: (c) => <ScopeBadge scopeKey={c.row.original.scope_key} /> },
  { accessorKey: 'result_code', header: '结果', cell: (c) => <ResultCell code={c.row.original.result_code} /> },
  { accessorKey: 'os_user', header: '操作者' },
  {
    accessorKey: 'peer_pid',
    header: 'pid',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.peer_pid} />,
  },
  {
    accessorKey: 'request_key',
    header: '请求键',
    enableSorting: false,
    cell: (c) => <code title={c.row.original.request_key}>{c.row.original.request_key.slice(0, 18)}</code>,
  },
];

function AuditSection() {
  const pages = useCursorPages();
  const key = pages.before === null ? 'audit_tail' : viewKey('audit_tail', { before: pages.before });
  const slot = useView<AuditTailData>(key);
  const items = slot.data?.items ?? [];
  const frame = useViewFrame(slot, { isEmpty: items.length === 0 });
  const next = slot.data?.next_before ?? null;
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="audit"
      title={
        <>
          <UiIcon icon={ScrollText} size={16} />
          <span>审计尾部</span>
          <span className="qp-section-count">{items.length}</span>
        </>
      }
      emptyText={pages.depth === 0 ? '当前没有审计记录' : '更早没有审计记录'}
    >
      <DataTable
        data={items}
        columns={AUDIT_COLUMNS}
        getRowId={(a) => a.audit_id}
        label="审计尾部"
        stale={frameIsStale(frame.state)}
        reverseStream={pages.depth === 0}
      />
      <CursorPager
        onBefore={next ? () => pages.older(next) : null}
        onAfter={pages.depth > 0 ? pages.newer : null}
        sampleUs={slot.meta?.as_of_us ?? null}
        busy={slot.status === 'loading'}
        live={pages.depth === 0}
      />
    </ViewFrame>
  );
}

// ---------------------------------------------------------------- env refs and build jobs

const ENV_COLUMNS: ColumnDef<EnvRefsData['items'][number], unknown>[] = [
  {
    accessorKey: 'env_id',
    header: 'env_id',
    cell: (c) => <code title={c.row.original.env_id}>{`${c.row.original.env_id.slice(0, 16)}…`}</code>,
  },
  {
    id: 'refs',
    header: '引用（策略代次）',
    enableSorting: false,
    cell: (c) =>
      c.row.original.refs.length > 0 ? (
        <span className="qp-code-text">{c.row.original.refs.join(' · ')}</span>
      ) : (
        <StatusPill kind="WARN" text="未引用" />
      ),
  },
];

function EnvRefsSection() {
  const slot = useView<EnvRefsData>('env_refs');
  const items = slot.data?.items ?? [];
  const frame = useViewFrame(slot, { isEmpty: items.length === 0 });
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="env-refs"
      title={
        <>
          <UiIcon icon={SquareTerminal} size={16} />
          <span>环境引用（只读）</span>
          {slot.data ? <span className="qp-section-count">catalog_ver {slot.data.catalog_ver}</span> : null}
        </>
      }
      emptyText="当前没有已构建的策略环境"
    >
      <DataTable data={items} columns={ENV_COLUMNS} getRowId={(r) => r.env_id} label="环境引用" stale={frameIsStale(frame.state)} />
      <p className="qp-note-line">
        网页不提供删除；未引用候选只用主机 CLI 列出：<code>qp deploy gc --list</code>
      </p>
    </ViewFrame>
  );
}

type JobsState =
  | { readonly kind: 'loading' }
  | { readonly kind: 'ready'; readonly jobs: readonly DeployJobView[] }
  | { readonly kind: 'error'; readonly code: string };

function JobLog({ jobId }: { jobId: string }) {
  const [state, setState] = useState<{ text: string | null; error: string | null } | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    void getJson<{ job?: DeployJobView } & Partial<DeployJobView>>(`/api/deploy/jobs/${encodeURIComponent(jobId)}`, ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      const job = r.body?.job ?? r.body;
      setState(r.http === 200 && job ? { text: job.log_tail ?? null, error: null } : { text: null, error: `HTTP_${r.http ?? 'NETWORK'}` });
    });
    return () => ctl.abort();
  }, [jobId]);
  if (state === null) return <p className="qp-note-line">正在读取日志…</p>;
  if (state.error) return <p className="qp-note-line">日志读取失败 · {state.error}</p>;
  return <LogViewer text={state.text} title={`任务 ${jobId} 日志`} truncatedNote="最多末尾 16 KiB" />;
}

function DeployJobsSection() {
  const engine = useEngine();
  const [state, setState] = useState<JobsState>({ kind: 'loading' });
  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => engine.subscribeJobs(() => reload()), [engine, reload]);
  useEffect(() => {
    const ctl = new AbortController();
    void getJson<DeployJobsResponse>('/api/deploy/jobs', ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      if (r.http === 200 && r.body) setState({ kind: 'ready', jobs: r.body.jobs });
      else setState({ kind: 'error', code: `HTTP_${r.http ?? 'NETWORK'}` });
    });
    return () => ctl.abort();
  }, [tick]);

  return (
    <section className="qp-panel-quiet" aria-label="部署任务" data-testid="deploy-jobs">
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={Hammer} size={16} />
          <span>环境构建任务（磁盘状态）</span>
          {state.kind === 'ready' ? <span className="qp-section-count">{state.jobs.length}</span> : null}
        </h2>
        <Button size="sm" onClick={reload}>
          <UiIcon icon={RefreshCw} size={14} />
          <span>刷新</span>
        </Button>
      </div>
      {state.kind === 'loading' ? <p className="qp-note-line">正在读取部署任务…</p> : null}
      {state.kind === 'error' ? (
        <p className="qp-note-line" role="alert">
          读取失败 · <code>{state.code}</code>
        </p>
      ) : null}
      {state.kind === 'ready' && state.jobs.length === 0 ? <p className="qp-note-line">没有构建任务记录</p> : null}
      {state.kind === 'ready' ? (
        <ul className="qp-job-list">
          {state.jobs.map((job) => (
            <li key={job.job_id} className="qp-job-item">
              <EnvBuildTimeline job={job} />
              <Collapsible>
                <CollapsibleTrigger className="qp-btn" data-size="sm">
                  <UiIcon icon={ScrollText} size={14} />
                  <span>查看日志</span>
                </CollapsibleTrigger>
                <CollapsibleContent>
                  <JobLog jobId={job.job_id} />
                </CollapsibleContent>
              </Collapsible>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}

export function ControlPage() {
  const [resumeTarget, setResumeTarget] = useState<ResumeManualPause | null>(null);
  return (
    <section aria-label="运维控制" className="qp-page">
      <PageMasthead
        eyebrow="运维控制"
        title="运维控制"
        sub="暂停、冻结、停机、长动作与审计。写入口按三层互锁启用，不可用时就近写明原因；CLI 专属操作只给出可复制的命令。"
      />
      <div className="qp-stack">
        <PausesSection onResume={setResumeTarget} />
        <BarriersSection />
        <ShutdownSection />
        <OperationsSection />
        <AuditSection />
        <EnvRefsSection />
        <DeployJobsSection />
      </div>
      <ResumeManualDialog pause={resumeTarget} onClose={() => setResumeTarget(null)} />
    </section>
  );
}
