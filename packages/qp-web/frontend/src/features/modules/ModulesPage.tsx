import type { ColumnDef } from '@tanstack/react-table';
import {
  Activity,
  ArrowRight,
  BellRing,
  BookOpen,
  ChartCandlestick,
  Cpu,
  Database,
  Link2,
  Network,
  RadioTower,
  ServerCog,
  SquareTerminal,
  type LucideIcon,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { KeyValueList, type KvRow } from '@/components/domain/KeyValueList';
import { Num } from '@/components/domain/Num';
import { GateBadge, ObsBadge, ProcBadge } from '@/components/domain/ObsBadge';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { LIFECYCLE_STEPS, PhaseSteps } from '@/components/domain/PhaseSteps';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { UnknownAge } from '@/components/domain/UnknownAge';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { DATA_BOOT_REFUSED_REASON, DataBootRefusedBanner } from '@/components/domain/ConfigDataRestart';
import { DataRestartAction } from '@/components/domain/OpsWrites';
import { UiIcon } from '@/components/ui/UiIcon';
import { SOURCE_COLUMNS, SubscribersSection } from './sourceColumns';
import { useLink, useView } from '@/hooks/useRealtime';
import { DATA_MODULE_HREF } from '@/lib/domain';
import { cmpDec, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type {
  ObsStatus,
  ReadinessFact,
  RuntimeInfoData,
  SessionFact,
  StrategySessionsData,
} from '@/types/wire';

type Actor = RuntimeInfoData['actors'][number];
type Child = RuntimeInfoData['children'][number];

const ts = (us: string | null | undefined) => <span className="qp-ts">{fmtTsUs(us ?? null)}</span>;

/**
 * One observed module. DISABLED/UNOBSERVED (or a field the producer does not send) show why there is nothing to
 * read instead of rows of dashes; STALE keeps the last sample framed as stale. `headerAction` sits in the title row
 * and stays visible in every state (a drill-down must not disappear with the quiet body).
 */
export function ModuleCard({
  title,
  icon,
  obs,
  present = true,
  rows,
  headerAction,
  children,
}: {
  title: string;
  icon: LucideIcon;
  obs: ObsStatus | null | undefined;
  present?: boolean;
  rows: readonly KvRow[];
  headerAction?: ReactNode;
  children?: ReactNode;
}) {
  const state = present ? (obs?.state ?? 'ABSENT') : 'ABSENT';
  const quiet = state === 'DISABLED' || state === 'UNOBSERVED' || state === 'ABSENT';
  return (
    <article className="qp-module" data-obs={state} data-testid={`module-${title}`}>
      <header className="qp-module-head">
        <h3 className="qp-module-title">
          <UiIcon icon={icon} size={16} />
          <span>{title}</span>
        </h3>
        {headerAction ? (
          <span className="flex flex-wrap items-center gap-3">
            <ObsBadge obs={present ? obs : null} withTime />
            {headerAction}
          </span>
        ) : (
          <ObsBadge obs={present ? obs : null} withTime />
        )}
      </header>
      {quiet ? (
        <p className="qp-module-quiet">
          {state === 'DISABLED'
            ? '该模块在当前配置下未启用'
            : state === 'UNOBSERVED'
              ? '没有可用的观测手段，不展示推测值'
              : '此 qp-exec 未提供该模块的观测字段'}
        </p>
      ) : (
        <>
          <KeyValueList rows={rows} />
          {children}
        </>
      )}
    </article>
  );
}

const SESSION_COLUMNS: ColumnDef<SessionFact, unknown>[] = [
  { id: 'broker', header: 'broker', accessorFn: (s) => s.domain.broker_id },
  { id: 'gateway', header: 'gateway_id', accessorFn: (s) => s.domain.gateway_id, cell: (c) => <code>{c.row.original.domain.gateway_id}</code> },
  { id: 'identity', header: 'identity', accessorFn: (s) => s.domain.identity, cell: (c) => <code>{c.row.original.domain.identity}</code> },
  { accessorKey: 'session_gen', header: 'session_gen', cell: (c) => <code>{c.row.original.session_gen}</code> },
  {
    accessorKey: 'state',
    header: '状态',
    cell: (c) =>
      c.row.original.state === 'LIVE' ? <StatusDot tone="ok" text="LIVE" /> : <StatusPill kind="WARN" text={c.row.original.state} />,
  },
];

const READINESS_COLUMNS: ColumnDef<ReadinessFact, unknown>[] = [
  { accessorKey: 'account_id', header: '账户', cell: (c) => <code>{c.row.original.account_id}</code> },
  { id: 'gw', header: 'gateway_id', accessorFn: (r) => r.domain.gateway_id },
  {
    accessorKey: 'readiness',
    header: '就绪度',
    cell: (c) =>
      c.row.original.readiness === 'READY' ? (
        <StatusDot tone="ok" text="READY" />
      ) : (
        <StatusPill kind={c.row.original.readiness === 'OFFLINE' ? 'DANGER' : 'WARN'} text={c.row.original.readiness} />
      ),
  },
  { accessorKey: 'state_ver', header: 'state_ver', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.state_ver} /> },
];

export const ACTOR_COLUMNS: ColumnDef<Actor, unknown>[] = [
  { accessorKey: 'account_id', header: '账户', cell: (c) => <code>{c.row.original.account_id}</code> },
  { accessorKey: 'gate_open', header: '交易门', cell: (c) => <GateBadge open={c.row.original.gate_open} /> },
  { accessorKey: 'readiness', header: '就绪度', cell: (c) => c.row.original.readiness ?? '—' },
  { accessorKey: 'mailbox_depth', header: '邮箱', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.mailbox_depth} /> },
  {
    accessorKey: 'active_intents',
    header: '活动意图',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.active_intents} />,
  },
  {
    accessorKey: 'unknown_cnt',
    header: 'UNKNOWN',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) =>
      cmpDec(c.row.original.unknown_cnt, '0') > 0 ? (
        <StatusPill kind="UNKNOWN" text={c.row.original.unknown_cnt} />
      ) : (
        <Num value={c.row.original.unknown_cnt} />
      ),
  },
  {
    id: 'unknown_age',
    header: '最长滞留',
    enableSorting: false,
    meta: { numeric: true },
    cell: (c) => (c.row.original.unknown_oldest_us ? <UnknownAge sinceUs={c.row.original.unknown_oldest_us} /> : <span className="qp-muted">—</span>),
  },
  {
    id: 'cancel',
    header: '撤单 P0/P1/P2/P3',
    enableSorting: false,
    meta: { numeric: true },
    cell: (c) => <span className="qp-num">{c.row.original.cancel_p0_p3?.join(' / ') ?? '—'}</span>,
  },
  { id: 'commit', header: '最近提交', enableSorting: false, cell: (c) => ts(c.row.original.last_commit_us) },
];

function ChildHeartbeat({ name }: { name: string }) {
  const sessions = useView<StrategySessionsData>('strategy_sessions');
  return ts(sessions.data?.items.find((s) => s.strategy_id === name)?.last_hb_us ?? null);
}

export const CHILD_COLUMNS: ColumnDef<Child, unknown>[] = [
  { accessorKey: 'kind', header: '类型', cell: (c) => (c.row.original.kind === 'data' ? 'qp-data' : c.row.original.kind === 'strategy' ? '策略' : c.row.original.kind) },
  { accessorKey: 'name', header: '名称', cell: (c) => <code>{c.row.original.name}</code> },
  { accessorKey: 'pid', header: 'PID', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.pid} /> },
  { accessorKey: 'proc_state', header: '进程', cell: (c) => <ProcBadge state={c.row.original.proc_state} /> },
  { accessorKey: 'run_id', header: 'run_id', cell: (c) => <code>{c.row.original.run_id ?? '—'}</code> },
  { accessorKey: 'started_us', header: '启动', enableSorting: false, cell: (c) => ts(c.row.original.started_us) },
  {
    accessorKey: 'last_exit_reason',
    header: '上次退出',
    cell: (c) => {
      const r = c.row.original;
      if (r.kind === 'data' && r.last_exit_reason === DATA_BOOT_REFUSED_REASON) {
        return (
          <strong className="text-[var(--danger)]" data-testid="data-boot-refused-cell">
            BOOT_REFUSED（{r.last_exit_reason}）
          </strong>
        );
      }
      return r.last_exit_reason ?? '—';
    },
  },
  {
    id: 'hb',
    header: '心跳',
    enableSorting: false,
    cell: (c) => (c.row.original.kind === 'strategy' ? <ChildHeartbeat name={c.row.original.name} /> : <span className="qp-muted">—</span>),
  },
];

function WebSelf() {
  const link = useLink();
  const w = link.meta?.web;
  return (
    <section className="qp-panel-quiet" aria-label="qp-web 自身" data-testid="web-self">
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={Network} size={16} />
          <span>qp-web 自身</span>
        </h2>
      </div>
      <KeyValueList
        rows={[
          ['版本', w?.web_ver ?? null],
          ['web_instance', w ? <code>{w.web_instance}</code> : null],
          ['SSE 客户端', w ? <span className="qp-num">{`${w.sse_clients} / ${w.sse_clients_max}`}</span> : null],
          ['视图缓存条目', w ? <Num value={w.cache_entries} /> : null],
          ['qp-exec 重连', w ? <Num value={w.exec_reconnects} /> : null],
          ['启动', w ? ts(w.started_us) : null],
        ]}
      />
    </section>
  );
}

export function ModulesPage() {
  const slot = useView<RuntimeInfoData>('runtime_info');
  const d = slot.data;
  const frame = useViewFrame(slot);
  const stale = frameIsStale(frame.state);
  const life = d?.lifecycle;
  return (
    <section aria-label="内部模块" className="qp-page">
      <PageMasthead
        title="内部模块"
      />

      <div className="qp-stack">
        <DataBootRefusedBanner />
        <ViewFrame
          {...frame}
          className="qp-panel-quiet"
          testId="modules-core"
          title={
            <>
              <UiIcon icon={Cpu} size={16} />
              <span>qp-exec 核心写者</span>
              {d ? <span className="qp-section-count">exec_state {d.exec_state}</span> : null}
              {d?.truncated ? <StatusPill kind="STALE" text="runtime_info 已截断：卡片不是全集" /> : null}
            </>
          }
        >
          {d ? (
            <>
              <div className="qp-lifecycle" data-testid="lifecycle">
                <span className="qp-lifecycle-label">生命周期</span>
                <PhaseSteps steps={LIFECYCLE_STEPS} current={life?.state ?? null} label="执行根生命周期" />
                <span className="qp-lifecycle-meta">
                  轮次 <Num value={life?.shutdown_attempt ?? null} /> · 阶段 {life?.phase ?? '—'} · 剩余挂单{' '}
                  <Num value={life?.open_orders_left ?? null} />
                </span>
              </div>
              <div className="qp-module-grid">
                <ModuleCard
                  title="事件循环"
                  icon={Activity}
                  obs={d.loop.obs}
                  rows={[
                    ['lag ms', <Num value={d.loop.lag_ms} />],
                    ['P99 ms', <Num value={d.loop.lag_p99_ms} />],
                    ['max ms', <Num value={d.loop.lag_max_ms ?? null} />],
                  ]}
                />
                <ModuleCard
                  title="Journal"
                  icon={BookOpen}
                  obs={d.journal.obs}
                  rows={[
                    ['synchronous', d.journal.synchronous],
                    ['DB bytes', <Num value={d.journal.db_bytes ?? null} />],
                    ['WAL bytes', <Num value={d.journal.wal_bytes} />],
                    ['60s 提交', <Num value={d.journal.commits_60s} />],
                    ['提交 P99 µs', <Num value={d.journal.commit_p99_us ?? null} />],
                    [
                      '写错误',
                      cmpDec(d.journal.write_errors, '0') > 0 ? (
                        <StatusPill kind="DANGER" text={d.journal.write_errors} />
                      ) : (
                        <Num value={d.journal.write_errors} />
                      ),
                    ],
                    ['收件箱积压', <Num value={d.journal.inbox_backlog ?? null} />],
                    ['最近检查点', ts(d.journal.last_checkpoint_us)],
                  ]}
                />
                <ModuleCard
                  title="参考报价缓存"
                  icon={Database}
                  obs={d.ref?.obs}
                  present={d.ref !== undefined}
                  rows={[
                    ['订阅 / 上限', <span className="qp-num">{`${d.ref?.subscribed_cnt ?? '—'} / ${d.ref?.subscribe_cap ?? '—'}`}</span>],
                    ['ref_gen', <Num value={d.ref?.ref_gen ?? null} />],
                    ['过期条数', <Num value={d.ref?.stale_cnt ?? null} />],
                    ['最旧年龄 ms', <Num value={d.ref?.oldest_age_ms ?? null} />],
                  ]}
                />
                <ModuleCard
                  title="对账器（全局）"
                  icon={ServerCog}
                  obs={d.recon?.obs}
                  present={d.recon !== undefined}
                  rows={[
                    ['最近核验', ts(d.recon?.last_verify_us)],
                    [
                      '未核销异常',
                      d.recon && cmpDec(d.recon.open_anomalies, '0') > 0 ? (
                        <StatusPill kind="WARN" text={d.recon.open_anomalies} />
                      ) : (
                        <Num value={d.recon?.open_anomalies ?? null} />
                      ),
                    ],
                  ]}
                />
                <ModuleCard
                  title="告警与机外心跳"
                  icon={BellRing}
                  obs={d.alert?.obs}
                  present={d.alert !== undefined}
                  rows={[
                    ['队列深度', <Num value={d.alert?.queue_depth ?? null} />],
                    ['最近 Webhook', ts(d.alert?.last_webhook_us)],
                    ['最近心跳', ts(d.alert?.last_heartbeat_us)],
                    ['降级原因', d.alert?.degraded_reason ? <StatusPill kind="WARN" text={d.alert.degraded_reason} /> : null],
                  ]}
                />
                <ModuleCard
                  title="qp-ctl"
                  icon={SquareTerminal}
                  obs={d.ctl?.obs}
                  present={d.ctl !== undefined}
                  rows={[
                    ['连接数', <Num value={d.ctl?.conn_count ?? null} />],
                    ['60s 读', <Num value={d.ctl?.reads_60s ?? null} />],
                    ['读 P99 µs', <Num value={d.ctl?.read_p99_us ?? null} />],
                    ['慢断开', <Num value={d.ctl?.slow_disconnects ?? null} />],
                  ]}
                />
                <ModuleCard
                  title="Gateway / Agent"
                  icon={Link2}
                  obs={d.gateway?.obs}
                  present={d.gateway !== undefined}
                  rows={[['已知暂停', d.gateway?.known_paused === null || d.gateway === undefined ? '未观测' : String(d.gateway.known_paused)]]}
                />
                <ModuleCard
                  title="qp-data"
                  icon={RadioTower}
                  obs={d.data.obs}
                  headerAction={
                    <Link to={DATA_MODULE_HREF} className="qp-section-link" data-testid="link-data-module">
                      查看 qp-data 内部 →
                    </Link>
                  }
                  rows={[
                    ['进程', <ProcBadge state={d.data.proc_state} />],
                    ['run_id', d.data.run_id ? <code>{d.data.run_id}</code> : null],
                    ['DataFeed', d.data.feed_addr ? <code>{d.data.feed_addr}</code> : null],
                    ['行情源', <Num value={`${d.data.sources.length}`} />],
                  ]}
                >
                  <div className="qp-module-actions">
                    <DataRestartAction testId="write-data-restart-modules" />
                  </div>
                </ModuleCard>
              </div>
            </>
          ) : null}
        </ViewFrame>

        <SubSection testId="sources" icon={RadioTower} title="qp-data 行情源" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable data={d?.data.sources ?? []} columns={SOURCE_COLUMNS} getRowId={(s) => s.source_id} label="行情源" stale={stale} emptyText="qp-data 未报告任何行情源" />
        </SubSection>

        <section className="qp-panel-quiet qp-subsection" aria-label="缓存 Bar 查询" data-testid="data-explorer-entry">
          <div className="qp-section-head">
            <h2 className="qp-section-title">
              <UiIcon icon={ChartCandlestick} size={16} />
              <span>qp-data 缓存 Bar 查询与缓存检视</span>
            </h2>
            <Link to={DATA_MODULE_HREF} className="qp-section-link" data-testid="link-data-explorer">
              <span>去 qp-data 内部页</span>
              <UiIcon icon={ArrowRight} size={14} />
            </Link>
          </div>
          <p className="qp-module-quiet">
            读穿查询（K 线探查）、检视摘要、缓存清单与缓存行、手动维护都在 qp-data 内部页及各行情源详情页。
          </p>
        </section>

        <SubSection testId="actors" icon={Cpu} title="账户执行体（actors）" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable data={d?.actors ?? []} columns={ACTOR_COLUMNS} getRowId={(a) => a.account_id} label="账户执行体" stale={stale} emptyText="没有账户执行体" />
        </SubSection>

        <SubSection testId="children" icon={ServerCog} title="子进程（qp-data 与策略）" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable data={d?.children ?? []} columns={CHILD_COLUMNS} getRowId={(c) => `${c.kind}:${c.name}`} label="子进程" stale={stale} emptyText="没有子进程" />
        </SubSection>

        <SubSection testId="sessions" icon={Link2} title="券商会话与账户就绪度" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable
            data={d?.sessions ?? []}
            columns={SESSION_COLUMNS}
            getRowId={(s) => `${s.domain.broker_id}/${s.domain.gateway_id}/${s.domain.identity}`}
            label="券商会话"
            stale={stale}
            emptyText="没有券商会话"
          />
          <DataTable
            data={d?.readiness ?? []}
            columns={READINESS_COLUMNS}
            getRowId={(r) => `${r.domain.gateway_id}/${r.account_id}`}
            label="账户就绪度"
            stale={stale}
          />
        </SubSection>

        <SubscribersSection />
        <WebSelf />
      </div>
    </section>
  );
}
