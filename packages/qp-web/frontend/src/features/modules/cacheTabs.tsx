// Source-page cache tabs: history inventory → one series' day blocks → cached rows; today's Live(D); staging blocks and
// day prefixes. Every table is a time-point snapshot read on demand from qp-data's cache (never a read-through, never
// polled). Selections live in the URL (`?tab=…&symbol=…&period=…`) so a view can be linked.

import type { ColumnDef } from '@tanstack/react-table';
import { Archive, CalendarDays, Database, Radio, Rows3, Scissors, Search, X, type LucideIcon } from 'lucide-react';
import { useId, useState, type FormEvent, type ReactNode } from 'react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import {
  BAR_PERIODS,
  BLOCKS_PAGE_MAX,
  dataInspectPath,
  getDataInspectBlocks,
  getDataInspectRows,
  getDataInspectSeries,
  ROWS_DAYS_MAX,
  type CachedDayMeta,
  type CachedRowsBody,
  type DataBarRow,
  type DataInspectEnvelope,
  type HistoryBlockRow,
  type HistorySeriesRow,
  type InspectParams,
  type InspectTier,
  type LiveSeriesRow,
  type PrefixSeriesRow,
  type SeriesRowOf,
  type StagingBlockRow,
} from '@/lib/api';
import { dataSourceHref } from '@/lib/domain';
import { calendarSpanDays, dateInputToDay, fmtTsUs, isCalendarDay } from '@/lib/time';

import { BAR_ROW_COLUMNS } from './DataBarExplorer';
import { InspectShell, type ShellState } from './summaryPanels';
import { useInspectRead, type InspectRead } from './useInspectRead';
import type { DataSummaryState } from './useDataSummary';

/** URL-held selection of the source page (`null` deletes a parameter). */
export interface DeepLink {
  readonly get: (key: string) => string | null;
  readonly set: (patch: Readonly<Record<string, string | null>>) => void;
}

const PAGE = '100';
const SYMBOL_RE = /^[0-9]{6}\.(SH|SZ)$/;
const PREFIX_RE = /^[0-9]{1,6}(\.(SH|SZ))?$/;
const ADJUST_MODES = ['NONE', 'FRONT_RATIO'] as const;
const PERIODS: readonly string[] = BAR_PERIODS;
const ts = (us: string | null | undefined) => <span className="qp-ts">{fmtTsUs(us ?? null)}</span>;
const dash = <span className="qp-muted">—</span>;
const genOf = (env: DataInspectEnvelope<unknown>) => `${env.generation.day ?? '-'}#${env.generation.rolls}`;

function shellState<T>(read: InspectRead<T>, isEmpty: (body: T) => boolean): ShellState {
  if (read.env === null) return read.phase === 'error' ? 'error' : 'loading';
  if (read.phase === 'error') return 'stale';
  return isEmpty(read.env.body) ? 'empty' : 'ready';
}

function OpenButton({ label, onClick, testId }: { label: string; onClick: () => void; testId: string }) {
  return (
    <Button size="sm" onClick={onClick} data-testid={testId}>
      {label}
    </Button>
  );
}

// ---------------------------------------------------------------- filters

interface Filter {
  readonly symbol?: string;
  readonly symbol_prefix?: string;
  readonly period?: string;
  readonly adjust_mode?: string;
}

const filterKey = (f: Filter) => `${f.symbol ?? ''}|${f.symbol_prefix ?? ''}|${f.period ?? ''}|${f.adjust_mode ?? ''}`;

/** Symbol (exact or prefix), period and (optionally) adjust-mode filter; applied on 「查询」 only. */
function FilterForm({ withAdjust, onApply, testId }: { withAdjust: boolean; onApply: (f: Filter) => void; testId: string }) {
  const ids = { mode: useId(), text: useId(), period: useId(), adjust: useId() };
  const [mode, setMode] = useState<'exact' | 'prefix'>('prefix');
  const [text, setText] = useState('');
  const [period, setPeriod] = useState('');
  const [adjust, setAdjust] = useState('');
  const [problem, setProblem] = useState<string | null>(null);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const t = text.trim();
    if (t !== '' && mode === 'exact' && !SYMBOL_RE.test(t)) return setProblem('精确标的须为 6 位代码加 .SH / .SZ');
    if (t !== '' && mode === 'prefix' && !PREFIX_RE.test(t)) return setProblem('前缀须为 1–6 位数字，可带 .SH / .SZ');
    setProblem(null);
    onApply({
      ...(t === '' ? {} : mode === 'exact' ? { symbol: t } : { symbol_prefix: t }),
      ...(period ? { period } : {}),
      ...(withAdjust && adjust ? { adjust_mode: adjust } : {}),
    });
  };
  return (
    <form className="flex flex-wrap items-end gap-4" onSubmit={submit} noValidate data-testid={testId}>
      <div className="qp-field">
        <label htmlFor={ids.mode} className="qp-label">
          标的匹配
        </label>
        <NativeSelect id={ids.mode} value={mode} onChange={(e) => setMode(e.currentTarget.value === 'exact' ? 'exact' : 'prefix')}>
          <option value="prefix">前缀</option>
          <option value="exact">精确</option>
        </NativeSelect>
      </div>
      <div className="qp-field">
        <label htmlFor={ids.text} className="qp-label">
          标的
        </label>
        <Input id={ids.text} value={text} placeholder={mode === 'exact' ? '600519.SH' : '6005'} autoComplete="off" spellCheck={false} onChange={(e) => setText(e.currentTarget.value)} />
      </div>
      <div className="qp-field">
        <label htmlFor={ids.period} className="qp-label">
          周期
        </label>
        <NativeSelect id={ids.period} value={period} onChange={(e) => setPeriod(e.currentTarget.value)}>
          <option value="">全部</option>
          {PERIODS.map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </NativeSelect>
      </div>
      {withAdjust ? (
        <div className="qp-field">
          <label htmlFor={ids.adjust} className="qp-label">
            复权
          </label>
          <NativeSelect id={ids.adjust} value={adjust} onChange={(e) => setAdjust(e.currentTarget.value)}>
            <option value="">全部</option>
            {ADJUST_MODES.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </NativeSelect>
        </div>
      ) : null}
      <Button type="submit" variant="primary">
        <UiIcon icon={Search} size={14} />
        <span>查询</span>
      </Button>
      {problem ? (
        <p className="qp-field-err m-0" role="alert">
          {problem}
        </p>
      ) : null}
    </form>
  );
}

// ---------------------------------------------------------------- paged series lists

interface PageMark {
  readonly cursor: string;
  readonly gen: string;
}

/** Cursor pages of one tier (≤100 rows a page). Pages are separate snapshots: a day change between them is flagged. */
function SeriesList<T extends InspectTier>({
  tier,
  params,
  columns,
  getRowId,
  testId,
  title,
  icon,
  emptyText,
}: {
  tier: T;
  params: InspectParams;
  columns: ColumnDef<SeriesRowOf[T], unknown>[];
  getRowId: (row: SeriesRowOf[T]) => string;
  testId: string;
  title: string;
  icon: LucideIcon;
  emptyText: string;
}) {
  const [stack, setStack] = useState<PageMark[]>([]);
  const after = stack.at(-1)?.cursor;
  const q: InspectParams = { ...params, after, limit: PAGE };
  const read = useInspectRead(dataInspectPath('series', { tier, ...q }), (signal) => getDataInspectSeries(tier, q, signal));
  const env = read.env;
  const page = env?.body ?? null;
  const dayChanged = env !== null && stack.length > 0 && stack[0]?.gen !== genOf(env);
  const badge = (
    <>
      {page ? (
        <span className="qp-section-count">
          第 {stack.length + 1} 页 · 本页 {page.items.length} 条 · 共 <Num value={page.total_matched} /> 条匹配
        </span>
      ) : null}
      {page?.next_cursor ? <StatusPill kind="STALE" text="部分（已截断）：仅显示本页" /> : null}
      {dayChanged ? <StatusPill kind="WARN" text="翻页期间 qp-data 已换日，请回到第一页重查" /> : null}
    </>
  );
  const pager = (
    <nav className="qp-pager" aria-label={`${title}分页`}>
      <Button size="sm" disabled={stack.length === 0 || read.phase === 'loading'} onClick={() => setStack((s) => s.slice(0, -1))}>
        上一页
      </Button>
      <Button
        size="sm"
        disabled={!page?.next_cursor || read.phase === 'loading'}
        onClick={() => env && page?.next_cursor && setStack((s) => [...s, { cursor: page.next_cursor as string, gen: s[0]?.gen ?? genOf(env) }])}
        data-testid={`${testId}-next`}
      >
        下一页
      </Button>
      <Button size="sm" onClick={read.reload} disabled={read.phase === 'loading'}>
        刷新
      </Button>
    </nav>
  );
  return (
    <InspectShell
      testId={testId}
      title={title}
      icon={icon}
      state={shellState(read, (b) => b.items.length === 0)}
      errorCode={read.errorCode}
      detail={read.detail}
      asOfUs={env?.as_of_us ?? null}
      onRetry={read.reload}
      badge={badge}
      actions={pager}
      emptyText={emptyText}
    >
      {page && page.items.length > 0 ? <DataTable data={page.items} columns={columns} getRowId={getRowId} label={title} /> : null}
    </InspectShell>
  );
}

// ---------------------------------------------------------------- cached rows (cache-direct read)

type RowsLine = DataBarRow & { readonly publish_seq: string | null };

const DAY_STATE: Readonly<Record<CachedDayMeta['state'], ReactNode>> = {
  CACHED: <StatusDot tone="ok" text="CACHED" />,
  STAGED: <StatusDot tone="ok" text="STAGED" />,
  EVICTED: <StatusPill kind="STALE" text="EVICTED（仅摘要）" />,
  ABSENT: <StatusDot tone="muted" text="ABSENT" />,
};

const DAY_COLUMNS: ColumnDef<CachedDayMeta, unknown>[] = [
  { accessorKey: 'day', header: '日期', cell: (c) => <code>{c.row.original.day}</code> },
  { accessorKey: 'state', header: '状态', cell: (c) => DAY_STATE[c.row.original.state] },
  { accessorKey: 'rows', header: '行', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
  { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
  { accessorKey: 'digest_hex', header: '块摘要', enableSorting: false, cell: (c) => (c.row.original.digest_hex ? <code>{c.row.original.digest_hex}</code> : dash) },
  { accessorKey: 'anchor_day', header: 'anchor_day', enableSorting: false, cell: (c) => c.row.original.anchor_day ?? '—' },
];

const SEQ_COLUMN: ColumnDef<RowsLine, unknown> = {
  id: 'publish_seq',
  header: 'publish_seq',
  enableSorting: false,
  meta: { numeric: true },
  cell: (c) => <Num value={c.row.original.publish_seq} />,
};
const ROW_COLUMNS = BAR_ROW_COLUMNS as unknown as ColumnDef<RowsLine, unknown>[];

/** Rows read straight from one cache tier. HISTORY / STAGING also list each day's state (no rows for EVICTED / ABSENT). */
export function CachedRowsPanel({ tier, params, onClose }: { tier: InspectTier; params: InspectParams; onClose: () => void }) {
  const read = useInspectRead(dataInspectPath('rows', { tier, ...params }), (signal) => getDataInspectRows(tier, params, signal));
  const body: CachedRowsBody | null = read.env?.body ?? null;
  const lines: RowsLine[] = body ? body.batch.rows.map((r, i) => ({ ...r, publish_seq: body.publish_seqs?.[i] ?? null })) : [];
  const ranged = tier === 'HISTORY' || tier === 'STAGING';
  const what = `${params['symbol'] ?? ''} ${params['period'] ?? ''}${ranged ? ` ${params['adjust_mode'] ?? 'NONE'} · ${params['start_day']}${params['end_day'] !== params['start_day'] ? ` – ${params['end_day']}` : ''}` : ''}`;
  return (
    <InspectShell
      testId="cached-rows"
      title={`缓存行 · ${what}`}
      icon={Rows3}
      state={shellState(read, () => false)}
      errorCode={read.errorCode}
      detail={read.detail}
      asOfUs={read.env?.as_of_us ?? null}
      onRetry={read.reload}
      badge={<span className="qp-section-count">缓存直读 · 不读穿</span>}
      actions={
        <Button size="sm" onClick={onClose} aria-label="关闭缓存行">
          <UiIcon icon={X} size={14} />
        </Button>
      }
    >
      {body ? (
        <div className="flex flex-col gap-3">
          <p className="m-0 flex flex-wrap gap-x-4 text-[13px]" data-testid="cached-rows-meta">
            <span>
              层 <code>{body.tier}</code>
            </span>
            <span>
              adjust_mode <code>{body.adjust_mode}</code>
            </span>
            <span>
              anchor_day <code>{body.batch.anchor_day ?? '—'}</code>
            </span>
            {body.cut_us ? <span>前缀截止 {ts(body.cut_us)}</span> : null}
            <span>
              行 <code>{lines.length}</code> · 缺口 <code>{body.batch.gaps.length}</code>
            </span>
          </p>
          {body.days.length > 0 ? <DataTable data={body.days} columns={DAY_COLUMNS} getRowId={(d) => d.day} label="逐日状态" /> : null}
          <DataTable
            data={lines}
            columns={body.publish_seqs ? [SEQ_COLUMN, ...ROW_COLUMNS] : ROW_COLUMNS}
            getRowId={(r) => r.bar_start_us}
            label="缓存行"
            emptyText={ranged ? '这些日没有缓存行（EVICTED / ABSENT 日只有状态；缓存直读从不向上游拉取）' : '没有缓存行'}
          />
        </div>
      ) : null}
    </InspectShell>
  );
}

// ---------------------------------------------------------------- history tab

const guardCell = (g: HistorySeriesRow['guard']) => (g === null ? dash : g === 'VERIFIED' ? <StatusDot tone="ok" text="VERIFIED" /> : <StatusPill kind="WARN" text="PROVISIONAL" />);

function historyColumns(onOpen: (r: HistorySeriesRow) => void): ColumnDef<HistorySeriesRow, unknown>[] {
  return [
    { accessorKey: 'symbol', header: '标的', cell: (c) => <code>{c.row.original.symbol}</code> },
    { accessorKey: 'period', header: '周期' },
    { accessorKey: 'adjust_mode', header: '复权' },
    { accessorKey: 'cached_days', header: '缓存天数', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.cached_days} /> },
    { accessorKey: 'evicted_days', header: '已淘汰天数', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.evicted_days} /> },
    { accessorKey: 'rows', header: '行数', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
    { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
    { accessorKey: 'first_day', header: '首日', enableSorting: false, cell: (c) => c.row.original.first_day ?? '—' },
    { accessorKey: 'last_day', header: '末日', enableSorting: false, cell: (c) => c.row.original.last_day ?? '—' },
    { accessorKey: 'anchor_day', header: 'anchor_day', enableSorting: false, cell: (c) => c.row.original.anchor_day ?? '—' },
    {
      accessorKey: 'lru_rank',
      header: 'LRU 名次',
      enableSorting: false,
      meta: { numeric: true },
      cell: (c) =>
        c.row.original.lru_rank === null ? (
          <span className="qp-muted" title="已全部淘汰，只剩逐日摘要：没有 LRU 名次">
            —（仅剩摘要）
          </span>
        ) : (
          <Num value={c.row.original.lru_rank} />
        ),
    },
    { accessorKey: 'guard', header: '锚日守卫', enableSorting: false, cell: (c) => guardCell(c.row.original.guard) },
    {
      id: 'open',
      header: '序列',
      enableSorting: false,
      cell: (c) => {
        const r = c.row.original;
        return <OpenButton label="逐日块" onClick={() => onOpen(r)} testId={`history-open-${r.symbol}-${r.period}-${r.adjust_mode}`} />;
      },
    },
  ];
}

function blockColumns(onRows: (day: string) => void): ColumnDef<HistoryBlockRow, unknown>[] {
  return [
    { accessorKey: 'day', header: '日期', cell: (c) => <code>{c.row.original.day}</code> },
    {
      accessorKey: 'state',
      header: '状态',
      cell: (c) => (c.row.original.state === 'CACHED' ? <StatusDot tone="ok" text="CACHED" /> : <StatusPill kind="STALE" text="EVICTED（仅摘要）" />),
    },
    { accessorKey: 'rows', header: '行', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
    { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
    { accessorKey: 'digest_hex', header: '块摘要', enableSorting: false, cell: (c) => <code>{c.row.original.digest_hex}</code> },
    { accessorKey: 'anchor_day', header: 'anchor_day', enableSorting: false, cell: (c) => c.row.original.anchor_day ?? '—' },
    {
      id: 'rows-open',
      header: '缓存行',
      enableSorting: false,
      cell: (c) => <OpenButton label="查看行" onClick={() => onRows(c.row.original.day)} testId={`block-rows-${c.row.original.day}`} />,
    },
  ];
}

/** `1d` reads up to 366 calendar days at once; minute periods one day at a time (from the block table). */
function DailyRangeForm({ start, end, onRead }: { start: string; end: string; onRead: (start: string, end: string) => void }) {
  const ids = { start: useId(), end: useId() };
  const iso = (d: string) => (d.length === 8 ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}` : '');
  const [a, setA] = useState(start);
  const [b, setB] = useState(end);
  const span = calendarSpanDays(a, b);
  const problem = !isCalendarDay(a) || !isCalendarDay(b) ? '请选择起止日' : span === null ? '起始日不能晚于截止日' : span > ROWS_DAYS_MAX ? `1d 一次最多 ${ROWS_DAYS_MAX} 个自然日` : null;
  return (
    <form
      className="flex flex-wrap items-end gap-4"
      noValidate
      data-testid="daily-range-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (problem === null) onRead(a, b);
      }}
    >
      <div className="qp-field">
        <label htmlFor={ids.start} className="qp-label">
          起始日
        </label>
        <Input id={ids.start} type="date" value={iso(a)} onChange={(e) => setA(dateInputToDay(e.currentTarget.value))} />
      </div>
      <div className="qp-field">
        <label htmlFor={ids.end} className="qp-label">
          截止日（含）
        </label>
        <Input id={ids.end} type="date" value={iso(b)} onChange={(e) => setB(dateInputToDay(e.currentTarget.value))} />
      </div>
      <Button type="submit" disabled={problem !== null}>
        <UiIcon icon={Rows3} size={14} />
        <span>查看区间缓存行</span>
      </Button>
      {problem && (a || b) ? (
        <p className="qp-field-err m-0" role="alert">
          {problem}
        </p>
      ) : null}
    </form>
  );
}

function SeriesPanel({ sourceId, symbol, period, adjust, deep }: { sourceId: string; symbol: string; period: string; adjust: string; deep: DeepLink }) {
  const [stack, setStack] = useState<string[]>([]);
  const after = stack.at(-1);
  const q: InspectParams = { source_id: sourceId, symbol, period, adjust_mode: adjust, after, limit: BLOCKS_PAGE_MAX };
  const read = useInspectRead(dataInspectPath('blocks', q), (signal) => getDataInspectBlocks(q, signal));
  const page = read.env?.body ?? null;
  const start = deep.get('start');
  const end = deep.get('end');
  const rowsOk = start !== null && end !== null && isCalendarDay(start) && isCalendarDay(end);
  const openRows = (a: string, b: string) => deep.set({ start: a, end: b });
  return (
    <div className="qp-stack">
      <InspectShell
        testId="series-panel"
        title={`逐日块 · ${symbol} ${period} ${adjust}`}
        icon={CalendarDays}
        state={shellState(read, (b) => b.items.length === 0)}
        errorCode={read.errorCode}
        detail={read.detail}
        asOfUs={read.env?.as_of_us ?? null}
        onRetry={read.reload}
        emptyText="该序列没有缓存块或淘汰摘要"
        badge={
          <>
            {page ? <span className="qp-section-count">第 {stack.length + 1} 页 · 本页 {page.items.length} 天（每页 ≤ 400）</span> : null}
            {page?.next_cursor ? <StatusPill kind="STALE" text="部分（已截断）：更多日在下一页" /> : null}
          </>
        }
        actions={
          <nav className="qp-pager" aria-label="逐日块分页">
            <Button size="sm" disabled={stack.length === 0} onClick={() => setStack((s) => s.slice(0, -1))}>
              上一页
            </Button>
            <Button size="sm" disabled={!page?.next_cursor} onClick={() => page?.next_cursor && setStack((s) => [...s, page.next_cursor as string])}>
              下一页
            </Button>
            <Button size="sm" onClick={() => deep.set({ symbol: null, period: null, adjust: null, start: null, end: null })} aria-label="关闭序列">
              <UiIcon icon={X} size={14} />
            </Button>
          </nav>
        }
      >
        {period === '1d' ? <DailyRangeForm key={`${start}-${end}`} start={start ?? ''} end={end ?? ''} onRead={openRows} /> : null}
        {page && page.items.length > 0 ? <DataTable data={page.items} columns={blockColumns((day) => openRows(day, day))} getRowId={(b) => b.day} label="逐日块" /> : null}
      </InspectShell>
      {rowsOk ? (
        <CachedRowsPanel
          key={`${start}-${end}`}
          tier="HISTORY"
          params={{ source_id: sourceId, symbol, period, adjust_mode: adjust, start_day: start, end_day: period === '1d' ? end : start }}
          onClose={() => deep.set({ start: null, end: null })}
        />
      ) : null}
    </div>
  );
}

function validSeries(deep: DeepLink): { symbol: string; period: string; adjust: string } | null {
  const symbol = deep.get('symbol');
  const period = deep.get('period');
  const adjust = deep.get('adjust') ?? 'NONE';
  if (symbol === null || !SYMBOL_RE.test(symbol) || period === null || !PERIODS.includes(period)) return null;
  if (!(ADJUST_MODES as readonly string[]).includes(adjust)) return null;
  return { symbol, period, adjust };
}

export function HistoryTab({ sourceId, deep }: { sourceId: string; deep: DeepLink }) {
  const [filter, setFilter] = useState<Filter>({});
  const series = validSeries(deep);
  const open = (r: HistorySeriesRow) => deep.set({ symbol: r.symbol, period: r.period, adjust: r.adjust_mode, start: null, end: null });
  return (
    <div className="qp-stack">
      <section className="qp-panel-quiet qp-subsection" aria-label="历史缓存筛选">
        <p className="qp-module-quiet">
          {sourceId} 在 HistoryStore 中的序列（含已全部淘汰、只剩摘要的序列）。时点快照，只在打开、查询、翻页或刷新时读取；不读穿、不触碰 LRU。
        </p>
        <FilterForm withAdjust onApply={setFilter} testId="history-filter" />
      </section>
      <SeriesList
        key={filterKey(filter)}
        tier="HISTORY"
        params={{ source_id: sourceId, ...filter }}
        columns={historyColumns(open)}
        getRowId={(r) => `${r.symbol}|${r.period}|${r.adjust_mode}`}
        testId="history-series"
        title="历史缓存序列"
        icon={Database}
        emptyText="没有匹配的历史缓存序列"
      />
      {series ? <SeriesPanel key={`${series.symbol}|${series.period}|${series.adjust}`} sourceId={sourceId} {...series} deep={deep} /> : null}
    </div>
  );
}

// ---------------------------------------------------------------- live tab

function liveColumns(onOpen: (r: LiveSeriesRow) => void): ColumnDef<LiveSeriesRow, unknown>[] {
  return [
    { accessorKey: 'symbol', header: '标的', cell: (c) => <code>{c.row.original.symbol}</code> },
    { accessorKey: 'period', header: '周期' },
    { accessorKey: 'rows', header: '行', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
    { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
    { id: 'first', header: '首窗开始', enableSorting: false, cell: (c) => ts(c.row.original.first_start_us) },
    { id: 'last', header: '末窗结束', enableSorting: false, cell: (c) => ts(c.row.original.last_end_us) },
    {
      id: 'seq',
      header: 'publish_seq',
      enableSorting: false,
      cell: (c) =>
        c.row.original.min_publish_seq === null ? (
          dash
        ) : (
          <span className="qp-num">
            <Num value={c.row.original.min_publish_seq} /> – <Num value={c.row.original.max_publish_seq} />
          </span>
        ),
    },
    { accessorKey: 'incomplete', header: '不完整', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.incomplete} /> },
    { accessorKey: 'source_changed', header: '换源', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.source_changed} /> },
    { id: 'sources', header: '来源', enableSorting: false, cell: (c) => <code>{c.row.original.sources.join(' ') || '—'}</code> },
    { id: 'takeover', header: '接管时刻', enableSorting: false, cell: (c) => ts(c.row.original.takeover_us) },
    {
      id: 'open',
      header: '行',
      enableSorting: false,
      cell: (c) => <OpenButton label="查看行" onClick={() => onOpen(c.row.original)} testId={`live-open-${c.row.original.symbol}-${c.row.original.period}`} />,
    },
  ];
}

/** Live(D) is shared by every source of the instance: it is shown on the bound SIGNAL source's page only. */
export function LiveTab({ sourceId, summary, deep }: { sourceId: string; summary: DataSummaryState; deep: DeepLink }) {
  const [filter, setFilter] = useState<Filter>({});
  const bound = summary.body?.bound_signal_source ?? null;
  if (summary.body === null) {
    return (
      <p className="qp-module-quiet" role="status" data-testid="live-gate">
        {summary.errorCode ? `无法确认当前绑定的 SIGNAL 源（检视摘要不可用：${summary.errorCode}）` : '正在确认当前绑定的 SIGNAL 源…'}
      </p>
    );
  }
  if (bound !== sourceId) {
    return (
      <p className="qp-module-quiet" role="status" data-testid="live-gate">
        当日实时 Live(D) 不按行情源分区，只在当前绑定的 SIGNAL 源页展示（当前绑定：{bound ?? '无'}）。
        {bound ? (
          <>
            {' '}
            <Link to={`${dataSourceHref(bound)}?tab=live`} className="qp-section-link">
              前往 {bound} 的当日实时
            </Link>
          </>
        ) : null}
      </p>
    );
  }
  const symbol = deep.get('symbol');
  const period = deep.get('period');
  const rowsOk = symbol !== null && SYMBOL_RE.test(symbol) && period !== null && PERIODS.includes(period);
  return (
    <div className="qp-stack">
      <section className="qp-panel-quiet qp-subsection" aria-label="当日实时筛选">
        <p className="qp-module-quiet">当日已封窗口（含每行 publish_seq 与逐行来源）。只读：没有任何操作按钮；时点快照，不随事件刷新。</p>
        <FilterForm withAdjust={false} onApply={setFilter} testId="live-filter" />
      </section>
      <SeriesList
        key={filterKey(filter)}
        tier="LIVE"
        params={{ ...filter }}
        columns={liveColumns((r) => deep.set({ symbol: r.symbol, period: r.period }))}
        getRowId={(r) => `${r.symbol}|${r.period}`}
        testId="live-series"
        title="当日实时 Live(D) 序列"
        icon={Radio}
        emptyText="Live(D) 中没有匹配的序列"
      />
      {rowsOk ? <CachedRowsPanel key={`${symbol}|${period}`} tier="LIVE" params={{ symbol, period }} onClose={() => deep.set({ symbol: null, period: null })} /> : null}
    </div>
  );
}

// ---------------------------------------------------------------- staging & prefix tab

function stagingColumns(onOpen: (r: StagingBlockRow) => void): ColumnDef<StagingBlockRow, unknown>[] {
  return [
    { accessorKey: 'day', header: '日期', cell: (c) => <code>{c.row.original.day}</code> },
    { accessorKey: 'symbol', header: '标的', cell: (c) => <code>{c.row.original.symbol}</code> },
    { accessorKey: 'period', header: '周期' },
    { accessorKey: 'adjust_mode', header: '复权' },
    { accessorKey: 'rows', header: '行', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
    { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
    { accessorKey: 'digest_hex', header: '块摘要', enableSorting: false, cell: (c) => <code>{c.row.original.digest_hex}</code> },
    {
      id: 'open',
      header: '行',
      enableSorting: false,
      cell: (c) => <OpenButton label="查看行" onClick={() => onOpen(c.row.original)} testId={`staging-open-${c.row.original.symbol}-${c.row.original.period}-${c.row.original.day}`} />,
    },
  ];
}

function prefixColumns(onOpen: (r: PrefixSeriesRow) => void): ColumnDef<PrefixSeriesRow, unknown>[] {
  return [
    { accessorKey: 'symbol', header: '标的', cell: (c) => <code>{c.row.original.symbol}</code> },
    { accessorKey: 'period', header: '周期' },
    { accessorKey: 'day', header: '日期', cell: (c) => <code>{c.row.original.day}</code> },
    { id: 'cut', header: '前缀截止', enableSorting: false, cell: (c) => ts(c.row.original.cut_us) },
    { accessorKey: 'rows', header: '行', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.rows} /> },
    { accessorKey: 'gaps', header: '缺口', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.gaps} /> },
    {
      id: 'open',
      header: '行',
      enableSorting: false,
      cell: (c) => <OpenButton label="查看行" onClick={() => onOpen(c.row.original)} testId={`prefix-open-${c.row.original.symbol}-${c.row.original.period}`} />,
    },
  ];
}

function stagingRows(sourceId: string, deep: DeepLink): { tier: InspectTier; params: InspectParams } | null {
  const kind = deep.get('kind');
  const symbol = deep.get('symbol');
  const period = deep.get('period');
  if (symbol === null || !SYMBOL_RE.test(symbol) || period === null || !PERIODS.includes(period)) return null;
  if (kind === 'PREFIX') return { tier: 'PREFIX', params: { source_id: sourceId, symbol, period } };
  const day = deep.get('day');
  const adjust = deep.get('adjust') ?? 'NONE';
  if (kind !== 'STAGING' || day === null || !isCalendarDay(day) || !(ADJUST_MODES as readonly string[]).includes(adjust)) return null;
  return { tier: 'STAGING', params: { source_id: sourceId, symbol, period, adjust_mode: adjust, start_day: day, end_day: day } };
}

export function StagingTab({ sourceId, deep }: { sourceId: string; deep: DeepLink }) {
  const rows = stagingRows(sourceId, deep);
  return (
    <div className="qp-stack">
      <p className="qp-module-quiet">盘后暂存块（等待次日转正的不复权整日块）与当日前缀（已定稿的当日前段）。只读，时点快照。</p>
      <SeriesList
        tier="STAGING"
        params={{ source_id: sourceId }}
        columns={stagingColumns((r) => deep.set({ kind: 'STAGING', symbol: r.symbol, period: r.period, adjust: r.adjust_mode, day: r.day }))}
        getRowId={(r) => `${r.symbol}|${r.period}|${r.adjust_mode}|${r.day}`}
        testId="staging-blocks"
        title="暂存块"
        icon={Archive}
        emptyText="没有暂存块"
      />
      <SeriesList
        tier="PREFIX"
        params={{ source_id: sourceId }}
        columns={prefixColumns((r) => deep.set({ kind: 'PREFIX', symbol: r.symbol, period: r.period, adjust: null, day: null }))}
        getRowId={(r) => `${r.symbol}|${r.period}`}
        testId="prefix-series"
        title="当日前缀"
        icon={Scissors}
        emptyText="没有当日前缀"
      />
      {rows ? (
        <CachedRowsPanel
          key={`${rows.tier}|${Object.values(rows.params).join('|')}`}
          tier={rows.tier}
          params={rows.params}
          onClose={() => deep.set({ kind: null, symbol: null, period: null, adjust: null, day: null })}
        />
      ) : null}
    </div>
  );
}
