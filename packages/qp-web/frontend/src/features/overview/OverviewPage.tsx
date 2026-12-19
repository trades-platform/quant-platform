import {
  flexRender,
  getCoreRowModel,
  useReactTable,
  type ColumnDef,
} from '@tanstack/react-table';
import {
  ArrowUpRight,
  ChevronRight,
  CircleCheck,
  Clock3,
  Inbox,
  OctagonAlert,
  Play,
  Power,
  TriangleAlert,
} from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link } from 'react-router';

import { Num } from '@/components/domain/Num';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusDot, StatusPill, type PillKind } from '@/components/domain/StatusPill';
import { TierAResumeDialog } from '@/components/domain/TierAResumeDialog';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useClock, useLink, useView } from '@/hooks/useRealtime';
import { pauseKindText, sourceRoleText, sourceStatusText, statusText } from '@/lib/domain';
import { cmpDec } from '@/lib/num';
import { ageMsBetween, fmtStopwatchMs, fmtTsUs } from '@/lib/time';
import type {
  AccountGatesData,
  AuditTailData,
  BarriersData,
  BaselinesData,
  OperationsData,
  RiskAndQueuesData,
  RuntimeInfoData,
  StrategySessionsData,
} from '@/types/wire';

interface ExceptionItem {
  readonly id: string;
  readonly level: 'P0' | 'P1' | 'P2' | 'P3';
  readonly kind: string;
  /** Plain-Chinese category shown in the pill; `kind` stays the stable data-kind hook. */
  readonly label: string;
  readonly pillKind: PillKind;
  readonly subject: string;
  readonly detail: string;
  readonly sinceUs: string | null;
  readonly hold?: boolean;
  readonly href?: string;
  readonly actionLabel?: string;
  readonly resumePause?: RiskAndQueuesData['pauses'][number] | undefined;
}

const LEVEL_TEXT: Readonly<Record<ExceptionItem['level'], string>> = { P0: '严重', P1: '警告', P2: '提示', P3: '提示' };

type AuditRow = AuditTailData['items'][number];

const AUDIT_COLUMNS: ColumnDef<AuditRow>[] = [
  {
    accessorKey: 'ts_us',
    header: '时间',
    cell: (info) => <span className="font-mono text-[var(--fg-3)]">{fmtTsUs(info.row.original.ts_us)}</span>,
  },
  {
    accessorKey: 'action',
    header: '动作',
    cell: (info) => <span className="font-mono font-semibold">{info.row.original.action}</span>,
  },
  {
    accessorKey: 'scope_key',
    header: '范围',
    cell: (info) => <code className="font-mono text-xs text-[var(--fg-2)]">{info.row.original.scope_key}</code>,
  },
  {
    accessorKey: 'result_code',
    header: '结果',
    cell: (info) => {
      const code = info.row.original.result_code;
      const ok = code === 'OK' || code === 'ACCEPTED';
      return ok ? <StatusDot tone="ok" text={code} /> : <StatusPill kind="DANGER" text={code} />;
    },
  },
  {
    accessorKey: 'os_user',
    header: '操作者',
    cell: (info) => <span className="text-[var(--fg-2)]">{info.row.original.os_user}</span>,
  },
  {
    accessorKey: 'request_key',
    header: '请求键',
    cell: (info) => <code className="font-mono text-xs text-[var(--fg-3)]">{info.row.original.request_key.slice(0, 18)}</code>,
  },
];

const OP_PHASES: Record<string, readonly string[]> = {
  strat_start: ['SPAWN', 'HELLO', 'LIVE'],
  strat_stop: ['FENCE', 'CANCEL', 'VERIFY', 'CLEARED'],
  strat_restart: ['FENCE', 'CANCEL', 'VERIFY', 'SPAWN', 'LIVE'],
  strat_switch: ['FENCE', 'ABORT', 'CANCEL', 'VERIFY', 'ACTIVATE', 'SPAWN'],
  shutdown: ['DRAINING', 'STOPPING', 'STOPPED_CLEAN'],
};

export function OverviewPage() {
  const link = useLink();
  const clock = useClock();

  const ri = useView<RuntimeInfoData>('runtime_info');
  const sessions = useView<StrategySessionsData>('strategy_sessions');
  const gates = useView<AccountGatesData>('account_gates');
  const barriers = useView<BarriersData>('barriers');
  const baselines = useView<BaselinesData>('baselines');
  const rq = useView<RiskAndQueuesData>('risk_and_queues');
  const ops = useView<OperationsData>('operations?active_only=true');
  const audit = useView<AuditTailData>('audit_tail');

  const [resumeTarget, setResumeTarget] = useState<RiskAndQueuesData['pauses'][number] | null>(null);

  const openHolds = useMemo(
    () => (barriers.data?.barriers ?? []).filter((b) => b.state === 'MANUAL_HOLD'),
    [barriers.data],
  );
  const activePauses = useMemo(
    () => (rq.data?.pauses ?? []).filter((p) => p.state === 'ACTIVE'),
    [rq.data],
  );
  const manualPauses = useMemo(
    () => activePauses.filter((p) => p.kind === 'MANUAL'),
    [activePauses],
  );

  const exceptions = useMemo<ExceptionItem[]>(() => {
    const out: ExceptionItem[] = [];
    for (const a of ri.data?.actors ?? []) {
      if (cmpDec(a.unknown_cnt, '0') > 0) {
        const ageMs = a.unknown_oldest_us ? ageMsBetween(clock.webNowUs, a.unknown_oldest_us) : null;
        out.push({
          id: `unk:${a.account_id}`,
          level: 'P0',
          kind: 'UNKNOWN',
          label: '未知委托',
          pillKind: 'UNKNOWN',
          subject: `账户 ${a.account_id}`,
          detail: `存在 ${a.unknown_cnt} 笔未知委托，新单门已即时关闭${ageMs !== null ? ` · 最长滞留 ${fmtStopwatchMs(ageMs)}` : ''}`,
          sinceUs: a.unknown_oldest_us,
          href: `/accounts/${encodeURIComponent(a.account_id)}`,
          actionLabel: '查看账户',
        });
      }
    }
    for (const b of openHolds) {
      out.push({
        id: `hold:${b.barrier_id}`,
        level: 'P0',
        kind: 'MANUAL_HOLD',
        label: '人工锁门',
        pillKind: 'MANUAL_HOLD',
        subject: `${b.account_id}${b.symbol ? ` · ${b.symbol}` : ''} (#${b.barrier_id})`,
        detail: `锁门屏障（${b.reason}）· 需主机 CLI 核验证据后关闭`,
        sinceUs: b.created_us,
        hold: true,
        href: `/accounts/${encodeURIComponent(b.account_id)}`,
        actionLabel: '查看账户',
      });
    }
    for (const p of activePauses) {
      out.push({
        id: `pause:${p.pause_id}`,
        level: p.kind === 'MANUAL' ? 'P1' : 'P0',
        kind: `${p.kind} 暂停`,
        label: `${pauseKindText(p.kind)}暂停`,
        pillKind: p.kind === 'MANUAL' ? 'WARN' : 'DANGER',
        subject: `${p.scope_key} (${p.pause_id})`,
        detail: `原因：${p.reason} · 版本 v${p.pause_ver}`,
        sinceUs: p.created_us,
        resumePause: p.kind === 'MANUAL' ? p : undefined,
      });
    }
    for (const s of ri.data?.data.sources ?? []) {
      if (s.status !== 'OK') {
        const isRef = s.role === 'REFERENCE';
        out.push({
          id: `src:${s.source_id}`,
          level: isRef ? 'P1' : 'P2',
          kind: `${s.role} 数据源`,
          label: sourceRoleText(s.role),
          pillKind: isRef ? 'DANGER' : 'WARN',
          subject: s.source_id,
          detail: isRef ? `${sourceStatusText(s.status)} · 阻塞下单定价` : `${sourceStatusText(s.status)} · 不影响账户`,
          sinceUs: s.last_recv_us,
          href: '/modules',
          actionLabel: '模块详情',
        });
      }
    }
    for (const st of sessions.data?.items ?? []) {
      for (const t of st.current_targets ?? []) {
        if (t.blocked.length > 0) {
          out.push({
            id: `blk:${st.strategy_id}:${t.target_id}`,
            level: 'P2',
            kind: '目标阻塞',
            label: '目标阻塞',
            pillKind: 'WARN',
            subject: `${st.strategy_id}/${t.book}/#${t.target_id}`,
            detail: t.blocked.join(', '),
            sinceUs: null,
            href: `/strategies/${encodeURIComponent(st.strategy_id)}`,
            actionLabel: '策略详情',
          });
        }
      }
    }
    for (const an of baselines.data?.open_anomalies ?? []) {
      if (!an.resolved) {
        out.push({
          id: `anom:${an.anomaly_id}`,
          level: 'P3',
          kind: '对账异常',
          label: '对账异常',
          pillKind: 'WARN',
          subject: `${an.account_id} #${an.anomaly_id}`,
          detail: an.kind,
          sinceUs: an.detected_us,
          href: `/accounts/${encodeURIComponent(an.account_id)}`,
          actionLabel: '查看',
        });
      }
    }
    return out.sort((a, b) => a.level.localeCompare(b.level));
  }, [ri.data, openHolds, activePauses, sessions.data, baselines.data, clock.webNowUs]);

  const auditRows = useMemo(() => [...(audit.data?.items ?? [])], [audit.data]);
  // eslint-disable-next-line react-hooks/incompatible-library
  const auditTable = useReactTable({
    data: auditRows,
    columns: AUDIT_COLUMNS,
    getCoreRowModel: getCoreRowModel(),
    getRowId: (row) => row.audit_id,
  });

  const bootSeq = ri.data?.boot_seq ?? link.meta?.exec.connected?.boot_seq ?? link.meta?.exec.observed_boot_seq ?? '—';
  const sampleUs = ri.meta?.as_of_us ?? null;
  const anyStale = !link.live || ri.stale || gates.stale || sessions.stale || barriers.stale;
  const allLoaded = ri.meta !== null && gates.meta !== null && barriers.meta !== null && sessions.meta !== null;

  const stratItems = sessions.data?.items ?? [];
  const liveStrats = stratItems.filter((s) => s.process.proc_state === 'LIVE').length;
  const sessionItems = ri.data?.sessions ?? [];
  const liveSessions = sessionItems.filter((s) => s.state === 'LIVE').length;
  const acctItems = gates.data?.items ?? [];
  const openGates = acctItems.filter((g) => g.gate_open).length;
  const hasUnknown = acctItems.some((g) => cmpDec(g.unknown_cnt, '0') > 0);
  const activeOps = ops.data?.items ?? [];
  const startAllowed = Boolean(link.meta?.exec.start.allowed);
  const canShutdown = link.live && link.lifecycle === 'RUNNING' && !link.writesLocked;

  return (
    <section aria-label="运行总览">
      <PageMasthead
        title="运行总览"
        sub={
          <>
            平台运行 · 第 {bootSeq} 轮 · 样本 {fmtTsUs(sampleUs)} · 执行态{' '}
            <strong className="font-semibold text-[var(--fg)]">{statusText(ri.data?.exec_state)}</strong>
          </>
        }
        actions={
          <>
            {manualPauses[0] ? (
              <Button
                variant="danger-outline"
                disabled={!link.live || link.writesLocked}
                data-testid="btn-open-resume-preview"
                onClick={() => setResumeTarget(manualPauses[0] ?? null)}
              >
                <span>预览解除人工暂停…</span>
              </Button>
            ) : null}
            {startAllowed ? (
              <Button variant="primary">
                <UiIcon icon={Play} size={16} />
                <span>启动平台…</span>
              </Button>
            ) : (
              <Button variant="default" disabled={!canShutdown}>
                <UiIcon icon={Power} size={16} />
                <span>停机…</span>
              </Button>
            )}
          </>
        }
      />

      {/* Key Metric Ribbon (editorial hairline strip, no box wall) */}
      <div
        className={anyStale ? 'qp-metric-ribbon qp-stale-frame px-5' : 'qp-metric-ribbon'}
        aria-label="运行关键指标"
      >
        <div className="qp-metric-cell">
          <div className="qp-metric-label">策略运行</div>
          <div className="qp-metric-value">
            {liveStrats} / {stratItems.length}
          </div>
          <div className="qp-metric-sub">{anyStale ? '数据过期' : '按心跳实时'}</div>
        </div>

        <div className="qp-metric-cell">
          <div className="qp-metric-label">账户交易门</div>
          <div className="qp-metric-value">
            {openGates} / {acctItems.length}
          </div>
          <div className="qp-metric-sub">
            {openHolds.length > 0 ? `屏障 ${openHolds.length} 未闭` : '全部畅通'}
          </div>
        </div>

        <div className="qp-metric-cell">
          <div className="qp-metric-label">事件循环延迟</div>
          <div className="qp-metric-value">
            <Num value={ri.data?.loop.lag_ms} /> ms
          </div>
          <div className="qp-metric-sub">
            P99 <Num value={ri.data?.loop.lag_p99_ms} /> ms
          </div>
        </div>

        <div className="qp-metric-cell">
          <div className="qp-metric-label">Journal 60s 提交</div>
          <div className="qp-metric-value">
            <Num value={ri.data?.journal.commits_60s} />
          </div>
          <div className="qp-metric-sub">
            写错误 <Num value={ri.data?.journal.write_errors} /> · {ri.data?.journal.synchronous ?? '—'}
          </div>
        </div>

        <div className="qp-metric-cell">
          <div className="qp-metric-label">券商会话</div>
          <div className="qp-metric-value">
            {liveSessions} / {sessionItems.length}
          </div>
          <div className="qp-metric-sub">qp-data {ri.data?.data.proc_state ?? '—'}</div>
        </div>
      </div>

      {/* Global MANUAL_HOLD Banner — strictly outside StaleBoundary */}
      {openHolds.length > 0 ? (
        <div className="qp-hold-banner" role="status" data-testid="manual-hold-banner">
          <div className="qp-hold-banner-body">
            <UiIcon icon={OctagonAlert} size={18} />
            <span>
              MANUAL_HOLD {openHolds.length} 项 · 生效暂停 {activePauses.length} 项
            </span>
          </div>
          <Link to="/control" className="qp-btn" data-size="sm">
            <span>前往运维</span>
            <UiIcon icon={ChevronRight} size={14} />
          </Link>
        </div>
      ) : null}

      {/* Priority Exceptions (hairline list, high-contrast pills ONLY for exceptions) */}
      <section
        className={anyStale ? 'qp-exc-section qp-stale-frame' : 'qp-exc-section qp-panel-quiet'}
        data-testid="section-exceptions"
        data-state={anyStale ? 'stale' : allLoaded ? 'ready' : 'loading'}
      >
        <div className="qp-section-head">
          <h2 className="qp-section-title">
            <UiIcon icon={TriangleAlert} size={16} />
            <span>异常与待处理事项</span>
            <span className="qp-section-count">{exceptions.length}</span>
            {anyStale ? <StatusPill kind="STALE" text={`数据过期 · ${fmtTsUs(sampleUs)}`} /> : null}
          </h2>
          <Link to="/control" className="qp-section-link">
            <span>进入运维控制</span>
            <UiIcon icon={ChevronRight} size={14} />
          </Link>
        </div>

        {exceptions.length === 0 ? (
          <div className="qp-empty-line">
            {allLoaded && !anyStale ? (
              <>
                <UiIcon icon={CircleCheck} size={16} />
                <span>已观测范围内无未闭屏障、未知委托或阻塞目标。</span>
              </>
            ) : (
              <>
                <UiIcon icon={Clock3} size={16} />
                <span>
                  {anyStale ? '数据已过期，最近已知异常列表为空（无法证明当前无异常）。' : '正在读取最新快照…'}
                </span>
              </>
            )}
          </div>
        ) : (
          <ul className="qp-exc-list">
            {exceptions.map((item) => (
              <li
                key={item.id}
                className="qp-exc-row"
                data-level={item.level}
                data-kind={item.kind}
                data-hold={item.hold ? 'true' : undefined}
              >
                <StatusPill kind={item.pillKind} text={`${LEVEL_TEXT[item.level]} · ${item.label}`} />
                <div className="qp-exc-text">
                  <strong className="font-mono text-[var(--fg)]">{item.subject}</strong>
                  <span className="text-[var(--fg-2)]">{item.detail}</span>
                  {item.sinceUs ? (
                    <span className="font-mono text-xs text-[var(--fg-3)]">起始 {fmtTsUs(item.sinceUs)}</span>
                  ) : null}
                </div>
                <div className="qp-exc-actions">
                  {item.resumePause ? (
                    <Button
                      variant="danger-outline"
                      size="sm"
                      disabled={!link.live || link.writesLocked}
                      onClick={() => setResumeTarget(item.resumePause ?? null)}
                    >
                      预览解除…
                    </Button>
                  ) : null}
                  {item.href ? (
                    <Link to={item.href} className="qp-btn" data-size="sm">
                      <span>{item.actionLabel ?? '详情'}</span>
                      <UiIcon icon={ChevronRight} size={14} />
                    </Link>
                  ) : null}
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Asymmetric Editorial Two-Column Workspace */}
      <div className="qp-editorial-grid">
        {/* LEFT MAIN COLUMN (~62%): Strategies Sheet + Recent Audit Table */}
        <div className="qp-col-stack">
          <section
            className={sessions.stale ? 'qp-stale-frame' : 'qp-panel-paper'}
            data-tone={liveStrats > 0 ? 'ok' : 'neutral'}
            data-view-key="strategy_sessions"
            data-state={sessions.status}
          >
            <div className="qp-section-head">
              <h2 className="qp-section-title">
                <span className="qp-section-num">01</span>
                <span>策略进程与运行目标</span>
                <span className="qp-section-count">
                  {liveStrats}/{stratItems.length} LIVE
                </span>
              </h2>
              <Link to="/strategies" className="qp-section-link">
                <span>全部策略</span>
                <UiIcon icon={ChevronRight} size={14} />
              </Link>
            </div>

            <div className="qp-table-wrap" tabIndex={0}>
              <table className="qp-table">
                <thead>
                  <tr>
                    <th>策略标识</th>
                    <th>进程与宿主</th>
                    <th>当前目标</th>
                    <th className="is-num">最近心跳</th>
                    <th className="is-num">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {stratItems.map((st) => {
                    const isLive = st.process.proc_state === 'LIVE';
                    const isCrashed = st.process.proc_state === 'CRASHED';
                    const t0 = st.current_targets?.[0];
                    return (
                      <tr key={st.strategy_id}>
                        <td className="font-mono font-semibold">{st.strategy_id}</td>
                        <td>
                          {isCrashed ? (
                            <StatusPill kind="DANGER" text={statusText('CRASHED')} />
                          ) : (
                            <StatusDot
                              tone={isLive ? 'ok' : 'muted'}
                              text={st.host_state ? `${statusText(st.process.proc_state)} · ${statusText(st.host_state)}` : statusText(st.process.proc_state)}
                            />
                          )}
                        </td>
                        <td>
                          {t0 ? (
                            t0.blocked.length > 0 ? (
                              <StatusPill kind="WARN" text={`${t0.book}#${t0.target_id} · ${t0.blocked[0]}`} />
                            ) : (
                              <span className="font-mono text-xs text-[var(--fg-2)]">
                                {t0.book} / #{t0.target_id} · {t0.state}
                              </span>
                            )
                          ) : (
                            <span className="text-[var(--fg-3)]">—</span>
                          )}
                        </td>
                        <td className="is-num text-xs text-[var(--fg-2)]">{fmtTsUs(st.last_hb_us)}</td>
                        <td className="is-num">
                          <Link to={`/strategies/${encodeURIComponent(st.strategy_id)}`} className="qp-section-link">
                            <span>详情</span>
                            <UiIcon icon={ChevronRight} size={14} />
                          </Link>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section
            className={audit.stale ? 'qp-stale-frame p-4' : 'qp-panel-quiet'}
            data-view-key="audit_tail"
            data-state={audit.status}
          >
            <div className="qp-section-head">
              <h2 className="qp-section-title">
                <span className="qp-section-num">02</span>
                <span>最近控制审计</span>
                <span className="qp-section-count">{auditRows.length}</span>
              </h2>
              <Link to="/control" className="qp-section-link">
                <span>完整审计日志</span>
                <UiIcon icon={ArrowUpRight} size={14} />
              </Link>
            </div>

            {auditRows.length === 0 ? (
              <div className="qp-empty-line">
                <UiIcon icon={Inbox} size={16} />
                <span>{audit.stale ? '最近已知审计记录为空（视图已过期）。' : '当前无最近审计记录。'}</span>
              </div>
            ) : (
              <div className="qp-table-wrap" tabIndex={0}>
                <table className="qp-table">
                  <thead>
                    {auditTable.getHeaderGroups().map((hg) => (
                      <tr key={hg.id}>
                        {hg.headers.map((header) => (
                          <th key={header.id} scope="col">
                            {flexRender(header.column.columnDef.header, header.getContext())}
                          </th>
                        ))}
                      </tr>
                    ))}
                  </thead>
                  <tbody>
                    {auditTable.getRowModel().rows.map((row) => (
                      <tr key={row.id}>
                        {row.getVisibleCells().map((cell) => (
                          <td key={cell.id}>{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>

        {/* RIGHT RAIL COLUMN (~38%): Accounts Paper Card + Sessions/Data + Active Long Ops */}
        <div className="qp-col-stack">
          <section
            className={gates.stale ? 'qp-stale-frame' : 'qp-panel-paper'}
            data-tone={hasUnknown ? 'unknown' : openHolds.length > 0 ? 'danger' : openGates < acctItems.length ? 'warn' : 'ok'}
            data-view-key="account_gates"
            data-state={gates.status}
          >
            <div className="qp-section-head">
              <h2 className="qp-section-title">
                <span className="qp-section-num">03</span>
                <span>账户与交易门</span>
              </h2>
              <Link to="/accounts" className="qp-section-link">
                <span>账户详情</span>
                <UiIcon icon={ChevronRight} size={14} />
              </Link>
            </div>

            <div className="qp-rail-list">
              {acctItems.map((g) => {
                const unk = cmpDec(g.unknown_cnt, '0') > 0;
                const actor = (ri.data?.actors ?? []).find((a) => a.account_id === g.account_id);
                return (
                  <div key={g.account_id} className="qp-rail-row">
                    <div className="min-w-0">
                      <Link to={`/accounts/${encodeURIComponent(g.account_id)}`} className="qp-rail-link">
                        {g.account_id}
                      </Link>
                      <span className="qp-rail-meta">
                        {g.account_type} · 活动意图 {actor?.active_intents ?? '0'} · {statusText(g.readiness)}
                      </span>
                    </div>
                    <div>
                      {unk ? (
                        <StatusPill kind="UNKNOWN" text={`未知 ${g.unknown_cnt}`} />
                      ) : g.gate_open ? (
                        <StatusDot tone="ok" text={statusText('OPEN')} />
                      ) : (
                        <StatusPill kind="DANGER" text={statusText('CLOSED')} />
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            <div className="qp-sheet-foot">
              <span>开放 {openGates}/{acctItems.length}</span>
              <span>未闭屏障 {openHolds.length}</span>
            </div>
          </section>

          <section className={ri.stale ? 'qp-stale-frame p-4' : 'qp-panel-quiet'} data-view-key="runtime_info" data-state={ri.status}>
            <div className="qp-section-head">
              <h2 className="qp-section-title">
                <span className="qp-section-num">04</span>
                <span>券商会话与行情源</span>
              </h2>
              <Link to="/modules" className="qp-section-link">
                <span>内部模块</span>
                <UiIcon icon={ChevronRight} size={14} />
              </Link>
            </div>

            <div className="qp-rail-list">
              {sessionItems.map((s) => (
                <div key={`${s.domain.gateway_id}:${s.domain.identity}`} className="qp-rail-row">
                  <div className="min-w-0">
                    <div className="truncate font-mono text-[13px] text-[var(--fg)]">
                      {s.domain.gateway_id} / {s.domain.identity}
                    </div>
                    <span className="qp-rail-meta">会话代次 {s.session_gen}</span>
                  </div>
                  {s.state === 'LIVE' ? (
                    <StatusDot tone="ok" text={statusText('LIVE')} />
                  ) : (
                    <StatusPill kind="WARN" text={statusText(s.state)} />
                  )}
                </div>
              ))}
              {(ri.data?.data.sources ?? []).map((src) => (
                <div key={src.source_id} className="qp-rail-row">
                  <div className="min-w-0">
                    <div className="truncate font-mono text-[13px] text-[var(--fg)]">{src.source_id}</div>
                    <span className="qp-rail-meta">
                      {sourceRoleText(src.role)} · 延迟 <Num value={src.lag_ms} /> ms
                    </span>
                  </div>
                  {src.status === 'OK' ? (
                    <StatusDot tone="ok" text={sourceStatusText('OK')} />
                  ) : (
                    <StatusPill kind={src.role === 'REFERENCE' ? 'DANGER' : 'WARN'} text={sourceStatusText(src.status)} />
                  )}
                </div>
              ))}
            </div>
          </section>

          <section className={ops.stale ? 'qp-stale-frame p-4' : 'qp-panel-quiet'} data-view-key="operations?active_only=true" data-state={ops.status}>
            <div className="qp-section-head">
              <h2 className="qp-section-title">
                <span className="qp-section-num">05</span>
                <span>进行中长动作</span>
                <span className="qp-section-count">{activeOps.length}</span>
              </h2>
              <Link to="/control" className="qp-section-link">
                <span>全部</span>
                <UiIcon icon={ChevronRight} size={14} />
              </Link>
            </div>

            {activeOps.length === 0 ? (
              <div className="qp-empty-line">当前无进行中的长动作或未决操作回执。</div>
            ) : (
              <div>
                {activeOps.map((op) => {
                  const steps = OP_PHASES[op.action] ?? [op.phase];
                  const curIdx = steps.indexOf(op.phase);
                  return (
                    <div key={op.operation_id} className="qp-op-card">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-[13px] font-semibold text-[var(--fg)]">
                          {op.action} · {op.scope_key}
                        </span>
                        <StatusPill kind={op.state === 'RUNNING' ? 'WARN' : 'OK'} text={op.state} />
                      </div>
                      <div className="qp-op-steps">
                        {steps.map((st, idx) => (
                          <span
                            key={st}
                            className="qp-op-step"
                            data-step={idx < curIdx ? 'done' : idx === curIdx ? 'current' : 'todo'}
                          >
                            {st}
                          </span>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </div>

      <TierAResumeDialog pause={resumeTarget} onClose={() => setResumeTarget(null)} />
    </section>
  );
}
