import type { ColumnDef } from '@tanstack/react-table';
import { ChartCandlestick, Search } from 'lucide-react';
import { useId, useRef, useState, type FormEvent } from 'react';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import {
  BAR_PERIODS,
  BARS_COUNT_MAX,
  DATA_ADJUST_MODES,
  getDataBars,
  type BarPeriod,
  type DataAdjustMode,
  type DataBarRow,
  type DataBarsBody,
  type DataBarsQuery,
  type FetchLike,
} from '@/lib/api';
import { cmpDec } from '@/lib/num';
import { fmtTsUs, MARKET_TZ_LABEL, marketLocalToUs } from '@/lib/time';

const SYMBOL_RE = /^[0-9]{6}\.(SH|SZ)$/;
const COUNT_RE = /^[1-9][0-9]{0,2}$/;
const RECENT_KEY = 'qp.dataBars.recent';
const RECENT_MAX = 8;
export const EMPTY_TEXT = '空结果（该区间无已封窗或定稿 Bar）';

type Phase =
  | { readonly kind: 'idle' }
  | { readonly kind: 'loading' }
  | { readonly kind: 'ok'; readonly body: DataBarsBody }
  | {
      readonly kind: 'error';
      readonly status: number | null;
      readonly code: string;
      readonly origin: string | null;
      readonly detail: string | null;
      readonly retryAfter: string | null;
    };

function loadRecent(): string[] {
  try {
    const raw = sessionStorage.getItem(RECENT_KEY);
    return raw ? raw.split(',').filter((s) => SYMBOL_RE.test(s)).slice(0, RECENT_MAX) : [];
  } catch {
    return [];
  }
}

function saveRecent(list: readonly string[]): void {
  try {
    sessionStorage.setItem(RECENT_KEY, list.join(','));
  } catch {
    // storage unavailable: the quick picks just do not survive a reload
  }
}

const flag = (on: boolean, yes: string, no: string) =>
  on ? <StatusPill kind="OK" text={yes} /> : <StatusPill kind="WARN" text={no} />;

export const BAR_ROW_COLUMNS: ColumnDef<DataBarRow, unknown>[] = [
  { id: 'start', header: `开始（${MARKET_TZ_LABEL}）`, enableSorting: false, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.bar_start_us)}</span> },
  { id: 'end', header: '结束', enableSorting: false, cell: (c) => <span className="qp-ts">{fmtTsUs(c.row.original.bar_end_us)}</span> },
  { id: 'open', header: '开', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="e4" value={c.row.original.open_e4} /> },
  { id: 'high', header: '高', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="e4" value={c.row.original.high_e4} /> },
  { id: 'low', header: '低', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="e4" value={c.row.original.low_e4} /> },
  { id: 'close', header: '收', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="e4" value={c.row.original.close_e4} /> },
  { id: 'volume', header: '量', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.volume} /> },
  { id: 'amount', header: '额', enableSorting: false, meta: { numeric: true }, cell: (c) => <Num kind="e4" value={c.row.original.amount_e4} /> },
  { id: 'final', header: '定稿', enableSorting: false, cell: (c) => flag(c.row.original.final, '定稿', '未定稿') },
  { id: 'complete', header: '完整', enableSorting: false, cell: (c) => flag(c.row.original.complete, '完整', '不完整') },
  {
    id: 'source',
    header: '来源',
    enableSorting: false,
    cell: (c) => (
      <span>
        <code>{c.row.original.source}</code> · {c.row.original.derivation}
        {c.row.original.source_changed ? <StatusPill kind="WARN" text="换源" /> : null}
      </span>
    ),
  },
];

function errorText(code: string, detail: string | null, field: string | null): string {
  switch (code) {
    case 'E_DATA_UNAVAILABLE':
      return 'qp-data 不可达：未运行、正在重启，或 2 秒内没有应答。';
    case 'E_VIEW_PENDING':
      return '查询过于频繁或上一次查询尚未结束，请稍后再试。';
    case 'E_DATA_PROTOCOL':
      return 'qp-data 的答复未通过自检（格式、复权或复权基准日不符），数据未展示。';
    case 'E_INVALID_PARAMS':
      return `参数不合法${field ? `：${field}` : ''}`;
    case 'E_NETWORK':
      return '无法连接 qp-web。';
    default:
      return detail ?? code;
  }
}

function ErrorPanel({ phase }: { phase: Extract<Phase, { kind: 'error' }> }) {
  const kind = phase.status !== null && phase.status >= 500 ? 'DANGER' : 'WARN';
  return (
    <div className="qp-empty-line" role="alert" data-testid="data-bars-error" data-code={phase.code}>
      <StatusPill kind={kind} text={phase.code} />
      <span>{phase.code === 'E_ADJUST_UNSUPPORTED' ? (phase.detail ?? '该行情源或 M1 不支持此复权方式') : errorText(phase.code, phase.detail, null)}</span>
      {phase.origin ? <span className="qp-muted">来源 {phase.origin}</span> : null}
      {phase.retryAfter ? <span className="qp-muted">{phase.retryAfter} 秒后可重试</span> : null}
    </div>
  );
}

function MetaStrip({ body }: { body: DataBarsBody }) {
  const b = body.batch;
  const sources = [...new Set(b.segments.map((s) => `${s.source}/${s.derivation}`))].join('、') || '—';
  // [data-key (stable), label, value]
  const items: [string, string, string][] = [
    ['adjust_mode', '复权', b.adjust_mode],
    ['anchor_day', '复权基准日', b.anchor_day ?? '—'],
    ['行数', '行数', String(b.rows.length)],
    ['缺口', '缺口', String(b.gaps.length)],
    ['分段来源', '来源', sources],
    ['feed_instance', '实例', body.feed_instance],
    ['run_id', 'run_id', body.run_id ?? '—'],
  ];
  return (
    <dl className="flex flex-wrap gap-x-6 gap-y-1 m-0 text-[13px]" data-testid="data-bars-meta">
      {items.map(([k, label, v]) => (
        <div key={k} className="flex gap-2" data-key={k}>
          <dt className="text-[var(--fg-2)]">{label}</dt>
          <dd className={k === 'anchor_day' ? 'm-0 font-semibold' : 'm-0'}>
            <code>{v}</code>
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** Explorer defaults from the qp-web settings (`/settings`); null fields keep the built-in defaults. */
export interface ExplorerDefaults {
  readonly bars_default_count: string | null;
  readonly bars_default_period: BarPeriod | null;
  readonly bars_default_adjust: DataAdjustMode | null;
  readonly explorer_symbols: readonly string[];
}

/**
 * Read-only cached-bar view for one symbol. Queries only on an explicit click (never polled), one request at a
 * time; every integer stays a decimal string from the wire to the cell.
 */
export function DataBarExplorer({ fetchImpl, defaults = null }: { fetchImpl?: FetchLike; defaults?: ExplorerDefaults | null }) {
  const ids = { symbol: useId(), period: useId(), adjust: useId(), mode: useId(), count: useId(), start: useId(), end: useId(), list: useId() };
  const [symbol, setSymbol] = useState('');
  const [period, setPeriod] = useState<BarPeriod>(defaults?.bars_default_period ?? '5m');
  const [adjust, setAdjust] = useState<DataAdjustMode>(defaults?.bars_default_adjust ?? 'NONE');
  const [mode, setMode] = useState<'bars' | 'history'>('bars');
  const [count, setCount] = useState(defaults?.bars_default_count ?? '100');
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [problem, setProblem] = useState<string | null>(null);
  const [phase, setPhase] = useState<Phase>({ kind: 'idle' });
  const [recent, setRecent] = useState<string[]>(loadRecent);
  const ctl = useRef<AbortController | null>(null);

  function build(): DataBarsQuery | string {
    const sym = symbol.trim().toUpperCase();
    if (!SYMBOL_RE.test(sym)) return '标的格式应为 6 位代码加 .SH / .SZ，例如 600519.SH';
    if (mode === 'bars') {
      if (!COUNT_RE.test(count) || cmpDec(count, BARS_COUNT_MAX) > 0) return `条数应为 1–${BARS_COUNT_MAX} 的整数`;
      return { mode, symbol: sym, period, adjustMode: adjust, count };
    }
    const s = marketLocalToUs(start);
    const e = marketLocalToUs(end);
    if (s === null || e === null) return '请填写完整的起止时间';
    if (cmpDec(s, e) >= 0) return '结束时间必须晚于开始时间';
    return { mode, symbol: sym, period, adjustMode: adjust, startUs: s, endUs: e };
  }

  async function onSubmit(ev: FormEvent<HTMLFormElement>) {
    ev.preventDefault();
    if (phase.kind === 'loading') return;
    const q = build();
    if (typeof q === 'string') {
      setProblem(q);
      return;
    }
    setProblem(null);
    setPhase({ kind: 'loading' });
    ctl.current?.abort();
    const c = new AbortController();
    ctl.current = c;
    const reply = await getDataBars(q, c.signal, fetchImpl);
    if (c.signal.aborted) return;
    if (reply.kind === 'ok') {
      setPhase({ kind: 'ok', body: reply.body });
      const next = [q.symbol, ...recent.filter((s) => s !== q.symbol)].slice(0, RECENT_MAX);
      setRecent(next);
      saveRecent(next);
    } else if (reply.kind === 'network') {
      setPhase({ kind: 'error', status: null, code: 'E_NETWORK', origin: null, detail: null, retryAfter: null });
    } else {
      const code = reply.code ?? `HTTP ${reply.status}`;
      const detail = code === 'E_INVALID_PARAMS' ? errorText(code, null, reply.field) : reply.detail;
      setPhase({ kind: 'error', status: reply.status, code, origin: reply.origin, detail, retryAfter: reply.retryAfter });
    }
  }

  const loading = phase.kind === 'loading';
  return (
    <section className="qp-panel-quiet qp-subsection" data-testid="data-bar-explorer" aria-label="缓存 Bar 查询">
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={ChartCandlestick} size={16} />
          <span>K 线查询</span>
        </h2>
      </div>
      <form className="flex flex-wrap items-end gap-4" onSubmit={onSubmit} noValidate data-testid="data-bars-form">
        <div className="qp-field">
          <label htmlFor={ids.symbol} className="qp-label">
            标的
          </label>
          <Input id={ids.symbol} list={ids.list} value={symbol} placeholder="600519.SH" autoComplete="off" spellCheck={false} onChange={(e) => setSymbol(e.currentTarget.value)} />
          <datalist id={ids.list}>
            {[...new Set([...recent, ...(defaults?.explorer_symbols ?? [])])].map((s) => (
              <option key={s} value={s} />
            ))}
          </datalist>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.period} className="qp-label">
            周期
          </label>
          <NativeSelect id={ids.period} value={period} onChange={(e) => setPeriod(e.currentTarget.value as BarPeriod)}>
            {BAR_PERIODS.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.adjust} className="qp-label">
            复权
          </label>
          <NativeSelect id={ids.adjust} value={adjust} onChange={(e) => setAdjust(e.currentTarget.value as DataAdjustMode)}>
            {DATA_ADJUST_MODES.map((m) => (
              <option key={m} value={m}>
                {m === 'NONE' ? 'NONE（不复权）' : 'FRONT_RATIO（等比前复权）'}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.mode} className="qp-label">
            范围
          </label>
          <NativeSelect id={ids.mode} value={mode} onChange={(e) => setMode(e.currentTarget.value === 'history' ? 'history' : 'bars')}>
            <option value="bars">最近 N 根</option>
            <option value="history">时间区间</option>
          </NativeSelect>
        </div>
        {mode === 'bars' ? (
          <div className="qp-field">
            <label htmlFor={ids.count} className="qp-label">
              条数（1–{BARS_COUNT_MAX}）
            </label>
            <Input id={ids.count} inputMode="numeric" value={count} onChange={(e) => setCount(e.currentTarget.value.trim())} />
          </div>
        ) : (
          <>
            <div className="qp-field">
              <label htmlFor={ids.start} className="qp-label">
                开始（{MARKET_TZ_LABEL}）
              </label>
              <Input id={ids.start} type="datetime-local" value={start} onChange={(e) => setStart(e.currentTarget.value)} />
            </div>
            <div className="qp-field">
              <label htmlFor={ids.end} className="qp-label">
                结束（{MARKET_TZ_LABEL}）
              </label>
              <Input id={ids.end} type="datetime-local" value={end} onChange={(e) => setEnd(e.currentTarget.value)} />
            </div>
          </>
        )}
        <Button type="submit" variant="primary" disabled={loading} aria-busy={loading} data-testid="data-bars-submit">
          <UiIcon icon={Search} size={16} />
          <span>{loading ? '查询中…' : '查询'}</span>
        </Button>
      </form>
      {problem ? (
        <p className="qp-field-err" role="alert" data-testid="data-bars-problem">
          {problem}
        </p>
      ) : null}
      <div className="mt-3" data-testid="data-bars-result" data-phase={phase.kind} aria-live="polite" aria-busy={loading}>
        {phase.kind === 'idle' ? <p className="qp-empty-line">填写标的与周期后点击「查询」；本区不会自动刷新。</p> : null}
        {phase.kind === 'loading' ? <p className="qp-empty-line">正在向 qp-data 查询…</p> : null}
        {phase.kind === 'error' ? <ErrorPanel phase={phase} /> : null}
        {phase.kind === 'ok' ? (
          <div className="flex flex-col gap-3">
            <MetaStrip body={phase.body} />
            <DataTable
              data={phase.body.batch.rows}
              columns={BAR_ROW_COLUMNS}
              getRowId={(r) => r.bar_start_us}
              label="缓存 Bar"
              emptyText={EMPTY_TEXT}
            />
          </div>
        ) : null}
      </div>
    </section>
  );
}
