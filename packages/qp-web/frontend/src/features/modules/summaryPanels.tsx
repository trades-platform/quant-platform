// Panels fed by the qp-data inspection summary (a time-point snapshot read over the inspector channel, never a
// read-through). Every panel shares the same states: loading, unavailable (with the reason), a snapshot, and a stale
// snapshot when the latest read failed.

import type { ColumnDef } from '@tanstack/react-table';
import { CircleAlert, Inbox, RefreshCw, RotateCw, type LucideIcon } from 'lucide-react';
import type { ReactNode } from 'react';

import { DataTable } from '@/components/domain/DataTable';
import { KeyValueList } from '@/components/domain/KeyValueList';
import { Num } from '@/components/domain/Num';
import { StaleBoundary } from '@/components/domain/StaleBoundary';
import { StatusPill } from '@/components/domain/StatusPill';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Skeleton } from '@/components/ui/Skeleton';
import { UiIcon } from '@/components/ui/UiIcon';
import { SUMMARY_SOURCES_MAX, type DataInspectSourceDetail, type DataInspectSummaryBody } from '@/lib/api';
import { fmtDurationUs, fmtTsUs } from '@/lib/time';

import { SourceIdCell } from './sourceColumns';
import type { DataSummaryState } from './useDataSummary';

const ts = (us: string | null | undefined) => <span className="qp-ts">{fmtTsUs(us ?? null)}</span>;
const pair = (a: string, b: string) => (
  <span className="qp-num">
    <Num value={a} /> / <Num value={b} />
  </span>
);
const list = (xs: readonly string[]) => (xs.length === 0 ? <span className="qp-muted">无</span> : <code>{xs.join(' ')}</code>);
const yesNo = (v: boolean) => (v ? '是' : '否');

export const HEAVY_GATE_NOTE = '交易日 09:15–15:30 禁止离线重拉与手动维护';

export const UNAVAILABLE_TEXT: Readonly<Record<string, string>> = {
  E_DATA_UNAVAILABLE: 'qp-data 未运行或不可达',
  E_DATA_INSPECT_UNSUPPORTED: '运行中的 qp-data 版本不支持检视',
  E_VIEW_PENDING: '检视通道忙，稍后重试',
  E_DATA_PROTOCOL: 'qp-data 应答不符合契约',
  E_EXEC_UNAVAILABLE: 'qp-exec 不可达，无法确定 qp-data 地址',
  E_NOT_FOUND: 'qp-data 缓存中没有该对象（可能已换日或重启）',
  E_INSTANCE_MISMATCH: 'qp-data 已换实例，请重查',
  E_CAPACITY: '应答超过 512 KiB 上限，请缩小范围',
  E_CALENDAR: '交易日历未覆盖今日，无读锚日',
  E_NETWORK: '无法连接 qp-web',
};

/** `检视摘要 · 时点快照 …` plus the manual refresh; lives in the page masthead. */
export function SummaryRefresh({ summary }: { summary: DataSummaryState }) {
  return (
    <Button size="sm" onClick={summary.refresh} disabled={summary.phase === 'loading'} aria-busy={summary.phase === 'loading'} data-testid="summary-refresh">
      <UiIcon icon={RefreshCw} size={14} />
      <span>刷新检视摘要</span>
    </Button>
  );
}

export function summaryLine(summary: DataSummaryState): string {
  const at = summary.asOfUs ? `时点快照 ${fmtTsUs(summary.asOfUs)}` : '尚无快照';
  return `qp-data 检视摘要 · ${at} · 页面可见时每 10 秒刷新`;
}

export type ShellState = 'loading' | 'error' | 'ready' | 'stale' | 'empty';

/**
 * The frame every inspection panel shares: loading skeleton, unavailable (code, reason, retry), the snapshot with its
 * as_of, and the last snapshot framed STALE when a later read failed.
 */
export function InspectShell({
  testId,
  title,
  icon,
  state,
  errorCode,
  detail = null,
  asOfUs,
  onRetry,
  badge,
  actions,
  emptyText,
  children,
}: {
  testId: string;
  title: string;
  icon: LucideIcon;
  state: ShellState;
  errorCode: string | null;
  detail?: string | null;
  asOfUs: string | null;
  onRetry: () => void;
  badge?: ReactNode;
  actions?: ReactNode;
  emptyText?: string;
  children?: ReactNode;
}) {
  return (
    <section className="qp-panel-quiet qp-subsection" aria-label={title} data-testid={testId} data-state={state} aria-busy={state === 'loading' ? true : undefined}>
      <StaleBoundary stale={state === 'stale'} sampleUs={asOfUs} reason={errorCode}>
        <div className="qp-section-head">
          <h2 className="qp-section-title">
            <UiIcon icon={icon} size={16} />
            <span>{title}</span>
            {asOfUs && state !== 'error' ? <span className="qp-section-count">时点快照 · {fmtTsUs(asOfUs)}</span> : null}
            {badge}
          </h2>
          {actions}
        </div>
        {state === 'loading' ? <Skeleton rows={3} /> : null}
        {state === 'error' ? (
          <div className="qp-frame-line" data-tone="danger" role="alert">
            <UiIcon icon={CircleAlert} size={16} />
            <span>
              读取失败 · <code>{errorCode}</code>
              {errorCode && UNAVAILABLE_TEXT[errorCode] ? ` · ${UNAVAILABLE_TEXT[errorCode]}` : detail ? ` · ${detail}` : ''}
            </span>
            <Button size="sm" onClick={onRetry}>
              <UiIcon icon={RotateCw} size={14} />
              <span>重试</span>
            </Button>
          </div>
        ) : null}
        {state === 'empty' ? (
          <div className="qp-frame-line" data-tone="muted" role="status">
            <UiIcon icon={Inbox} size={16} />
            <span>{emptyText ?? '没有记录'}</span>
          </div>
        ) : null}
        {state === 'ready' || state === 'stale' || state === 'empty' ? children : null}
      </StaleBoundary>
    </section>
  );
}

/** One summary-fed panel with the shared loading / unavailable / snapshot / stale states. */
export function SummaryPanel({
  summary,
  testId,
  title,
  icon,
  badge,
  children,
}: {
  summary: DataSummaryState;
  testId: string;
  title: string;
  icon: LucideIcon;
  badge?: (body: DataInspectSummaryBody) => ReactNode;
  children: (body: DataInspectSummaryBody) => ReactNode;
}) {
  const body = summary.body;
  const state: ShellState = body === null ? (summary.errorCode === null ? 'loading' : 'error') : summary.errorCode === null ? 'ready' : 'stale';
  return (
    <InspectShell
      testId={testId}
      title={title}
      icon={icon}
      state={state}
      errorCode={summary.errorCode}
      asOfUs={body?.as_of_us ?? null}
      onRetry={summary.refresh}
      badge={body && badge ? badge(body) : null}
    >
      {body ? children(body) : null}
    </InspectShell>
  );
}

// ---------------------------------------------------------------- A: read anchor and sequence numbers

export function SummaryClockRows({ body }: { body: DataInspectSummaryBody }) {
  return (
    <KeyValueList
      testId="data-clock-rows"
      rows={[
        ['读锚日 D', body.day ? <code>{body.day}</code> : <span className="qp-muted">日历未覆盖今日（无读锚）</span>],
        ['换日次数', <Num value={body.day_rolls} />],
        ['epoch_seq', <Num value={body.epoch_seq} />],
        ['current_seq', <Num value={body.current_seq} />],
        ['T(s)', ts(body.t_cut_us)],
        ['允许迟到', fmtDurationUs(body.allowed_lateness_us)],
        ['as_of_us', ts(body.as_of_us)],
        ['订阅 / 观测标的', pair(body.subscribed_symbols, body.observed_symbols)],
        ['跨日丢弃 / 隔离连接', pair(body.dropped_off_day, body.isolated_conns)],
        ['维护操作', list(body.maint_ops)],
        ['进行中维护', body.maint_active ? <code>{body.maint_active}</code> : null],
      ]}
    />
  );
}

// ---------------------------------------------------------------- B: what every source declares

export function bindingText(s: DataInspectSourceDetail): string {
  if (s.bound_signal) return '绑定 SIGNAL';
  if (s.fallback) return '兜底';
  return '未绑定';
}

export function trustText(s: DataInspectSourceDetail): string {
  return s.is_external ? '外部（仅作信号）' : '可信';
}

const rollups = (s: DataInspectSourceDetail) => s.caps.rollup_pairs.map(([a, b]) => `${a}→${b}`);

const SOURCE_CAPS_COLUMNS: ColumnDef<DataInspectSourceDetail, unknown>[] = [
  { accessorKey: 'source_id', header: '源', cell: (c) => <SourceIdCell id={c.row.original.source_id} /> },
  { accessorKey: 'role', header: '角色' },
  { id: 'binding', header: '绑定', cell: (c) => bindingText(c.row.original) },
  { id: 'trust', header: '外部 / 可信', cell: (c) => trustText(c.row.original) },
  {
    id: 'heavy',
    header: 'heavy_gate',
    cell: (c) => (c.row.original.caps.heavy_gate ? <span title={HEAVY_GATE_NOTE}>是 · 盘中禁重拉</span> : '否'),
  },
  { id: 'native', header: '原生周期', enableSorting: false, cell: (c) => list(c.row.original.caps.native_bar_periods) },
  { id: 'rollup', header: '上卷对', enableSorting: false, cell: (c) => list(rollups(c.row.original)) },
  { id: 'adjust', header: '复权模式', enableSorting: false, cell: (c) => list(c.row.original.caps.supported_adjust_modes) },
  { id: 'wm', header: '水位能力', cell: (c) => yesNo(c.row.original.supports_watermark) },
  {
    id: 'sealed',
    header: '封窗 水位 / 截止',
    enableSorting: false,
    meta: { numeric: true },
    cell: (c) => pair(c.row.original.sealed_watermark, c.row.original.sealed_deadline),
  },
  { accessorKey: 'late_count', header: '迟到', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.late_count} /> },
];

export function SourceCapsTable({ body }: { body: DataInspectSummaryBody }) {
  return <DataTable data={body.sources} columns={SOURCE_CAPS_COLUMNS} getRowId={(s) => s.source_id} label="行情源能力" emptyText="qp-data 未报告任何行情源" />;
}

export function sourcesTruncatedBadge(body: DataInspectSummaryBody): ReactNode {
  return body.sources.length >= SUMMARY_SOURCES_MAX ? (
    <StatusPill kind="STALE" text={`部分（已截断）：仅前 ${SUMMARY_SOURCES_MAX} 个行情源`} />
  ) : null;
}

/** Source overview, lower half: what this one source declares and how it sealed windows. */
export function SourceCapsRows({ body, sourceId }: { body: DataInspectSummaryBody; sourceId: string }) {
  const s = body.sources.find((x) => x.source_id === sourceId);
  if (s === undefined) {
    return (
      <p className="qp-module-quiet" data-testid="source-caps-missing">
        检视摘要未包含该行情源（qp-data 未注册该源{body.sources.length >= SUMMARY_SOURCES_MAX ? '，或超出摘要的前 16 个源' : ''}）
      </p>
    );
  }
  return (
    <KeyValueList
      testId="source-caps-rows"
      rows={[
        ['角色', <code>{s.role}</code>],
        ['绑定', s.bound_signal ? <Badge tone="ok">绑定 SIGNAL</Badge> : bindingText(s)],
        ['外部 / 可信', trustText(s)],
        ['heavy_gate', s.caps.heavy_gate ? `是 · ${HEAVY_GATE_NOTE}` : '否'],
        ['原生周期', list(s.caps.native_bar_periods)],
        ['上卷对', list(rollups(s))],
        ['复权模式', list(s.caps.supported_adjust_modes)],
        ['水位能力', yesNo(s.supports_watermark)],
        ['原生序号 / tick 历史 / 下载', `${yesNo(s.caps.has_native_seq)} / ${yesNo(s.caps.supports_tick_history)} / ${yesNo(s.caps.supports_download)}`],
        ['单次标的上限', <Num value={s.caps.max_symbols_per_call} />],
        ['封窗 水位 / 截止', pair(s.sealed_watermark, s.sealed_deadline)],
        ['迟到', <Num value={s.late_count} />],
      ]}
    />
  );
}

// ---------------------------------------------------------------- C: cache overview

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <h3 className="qp-module-title">{title}</h3>
      {children}
    </div>
  );
}

export function CacheOverview({ body }: { body: DataInspectSummaryBody }) {
  const h = body.history;
  return (
    <div className="qp-module-grid" data-testid="cache-overview-groups">
      <Group title="HistoryStore">
        <KeyValueList
          rows={[
            ['行 / 上限', pair(h.rows, h.max_rows)],
            ['淘汰摘要 / 上限', pair(h.digests, h.max_digests)],
            ['序列（其中仅剩摘要）', pair(h.series, h.evicted_only_series)],
            ['日块', <Num value={h.blocks} />],
            ['单读上限（行）', <Num value={h.max_read_rows} />],
          ]}
        />
      </Group>
      <Group title="当日实时 Live(D)">
        <KeyValueList
          rows={[
            ['序列', <Num value={body.live.series} />],
            ['行', <Num value={body.live.rows} />],
            ['缺口', <Num value={body.live.gaps} />],
            ['每序列上限', <Num value={body.live.max_bars_per_series} />],
          ]}
        />
      </Group>
      <Group title="暂存、前缀与锚日守卫">
        <KeyValueList
          rows={[
            ['暂存块', <Num value={h.staging_blocks} />],
            ['当日前缀序列', <Num value={h.prefix_series} />],
            ['守卫 VERIFIED / PROVISIONAL', pair(h.guard_verified, h.guard_provisional)],
            ['守卫失败', <Num value={h.guard_failures} />],
            ['转正 / 拒转', pair(h.promoted, h.stage_rejected)],
          ]}
        />
      </Group>
      <Group title="历史加载器">
        <KeyValueList
          rows={[
            ['并发', <Num value={body.loader.concurrency} />],
            ['在途', <Num value={body.loader.inflight} />],
            ['上游调用', <Num value={body.loader.upstream_calls} />],
          ]}
        />
      </Group>
    </div>
  );
}

// ---------------------------------------------------------------- D: schedule

export function ScheduleRows({ body }: { body: DataInspectSummaryBody }) {
  const s = body.schedule;
  return (
    <KeyValueList
      testId="schedule-rows"
      rows={[
        ['盘后暂存完成日', s.post_close_done_day ? <code>{s.post_close_done_day}</code> : <span className="qp-muted">本实例尚未执行</span>],
        ['盘前预热完成日', s.pre_open_done_day ? <code>{s.pre_open_done_day}</code> : <span className="qp-muted">本实例尚未执行</span>],
        ['history_warm_days', <Num value={s.history_warm_days} />],
        ['post_close_delay', fmtDurationUs(s.post_close_delay_us)],
        ['pre_open_ready_hms', <code>{s.pre_open_ready_hms}</code>],
        ['front_warm_series', <Num value={s.front_warm_series} />],
      ]}
    />
  );
}
