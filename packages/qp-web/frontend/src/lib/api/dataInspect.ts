// GET /api/data/inspect/{summary, maint/<op_id>}: read-only qp-data inspection (cache direct, never a read-through).
// Requests from this tab are single-flight (one at a time, in order): qp-web keeps at most one inspector connection
// and answers 503 E_VIEW_PENDING to a second one. Never polled on a timer, never retried. Integers arrive as decimal
// strings. Always sends X-QP-Web: 1 and cache: 'no-store'.

import type { DataBarsBody } from './dataBars';
import type { FetchLike } from './http';

export const DATA_MAINT_OP_ID_RE = /^dm-[0-9a-f]{24}$/;
export const DATA_MAINT_OPS = ['VERIFY', 'PREFETCH'] as const;
export type DataMaintOp = (typeof DATA_MAINT_OPS)[number];
export type DataMaintOutcome = 'MATCH' | 'CONFLICT' | 'UNCACHED' | 'LOADED' | 'ALREADY' | 'NOT_CACHED_GUARD' | 'UNAVAILABLE';

export interface DataMaintBrief {
  readonly op_id: string;
  readonly op: DataMaintOp;
  readonly source_id: string;
  readonly symbol: string;
  readonly period: string;
  readonly adjust_mode: string;
  readonly start_day: string;
  readonly end_day: string;
  readonly state: 'RUNNING' | 'SUCCEEDED' | 'FAILED';
  readonly summary: string | null;
  readonly started_us: string;
  readonly finished_us: string | null;
}

/** `DataCapsView`: what the source declares (sorted lists). */
export interface DataCapsView {
  readonly roles: readonly string[];
  readonly heavy_gate: boolean;
  readonly max_symbols_per_call: string;
  readonly has_native_seq: boolean;
  readonly supports_tick_history: boolean;
  readonly supports_download: boolean;
  readonly native_bar_periods: readonly string[];
  readonly rollup_pairs: readonly (readonly [string, string])[];
  readonly supported_adjust_modes: readonly string[];
}

export interface DataInspectSourceDetail {
  readonly source_id: string;
  readonly role: 'SIGNAL' | 'REFERENCE';
  readonly is_external: boolean;
  readonly bound_signal: boolean;
  readonly fallback: boolean;
  readonly supports_watermark: boolean;
  readonly health: {
    readonly status: string;
    readonly lag_ms: string | null;
    readonly last_recv_us: string | null;
    readonly last_error?: string | null;
  };
  /** Windows this source sealed by watermark / by deadline, and late arrivals (counts). */
  readonly sealed_watermark: string;
  readonly sealed_deadline: string;
  readonly late_count: string;
  readonly caps: DataCapsView;
}

export interface HistoryStoreStats {
  readonly rows: string;
  readonly max_rows: string;
  readonly digests: string;
  readonly max_digests: string;
  readonly series: string;
  readonly evicted_only_series: string;
  readonly blocks: string;
  readonly max_read_rows: string;
  readonly staging_blocks: string;
  readonly prefix_series: string;
  readonly guard_verified: string;
  readonly guard_provisional: string;
  readonly guard_failures: string;
  readonly promoted: string;
  readonly stage_rejected: string;
}

export interface DataScheduleStats {
  readonly history_warm_days: string;
  readonly post_close_delay_us: string;
  readonly pre_open_ready_hms: string;
  readonly front_warm_series: string;
  readonly post_close_done_day: string | null;
  readonly pre_open_done_day: string | null;
}

/** qp-data caps the summary's `sources` at this many entries. */
export const SUMMARY_SOURCES_MAX = 16;

/** `DataInspectSummary`: one time-point snapshot of the qp-data instance. Integers are decimal strings. */
export interface DataInspectSummaryBody {
  readonly feed_instance: string;
  readonly run_id: string;
  readonly as_of_us: string;
  /** The read anchor day D (null: the calendar does not cover today). */
  readonly day: string | null;
  readonly day_rolls: string;
  readonly epoch_seq: string;
  readonly current_seq: string;
  readonly t_cut_us: string;
  readonly allowed_lateness_us: string;
  readonly bound_signal_source: string | null;
  readonly sources: readonly DataInspectSourceDetail[];
  readonly history: HistoryStoreStats;
  readonly live: { readonly series: string; readonly rows: string; readonly gaps: string; readonly max_bars_per_series: string };
  readonly loader: { readonly concurrency: string; readonly inflight: string; readonly upstream_calls: string };
  readonly schedule: DataScheduleStats;
  readonly subscribed_symbols: string;
  readonly observed_symbols: string;
  readonly dropped_off_day: string;
  readonly isolated_conns: string;
  readonly maint_ops: readonly string[];
  readonly maint_active: string | null;
  readonly maint_recent: readonly DataMaintBrief[];
}

export interface DataMaintDay {
  readonly day: string;
  readonly outcome: DataMaintOutcome;
  readonly code: string | null;
  readonly cached_digest: string | null;
  readonly upstream_digest: string | null;
  readonly rows: string | null;
}

export interface DataMaintResult {
  readonly op_id: string;
  readonly op: DataMaintOp;
  readonly state: 'RUNNING' | 'SUCCEEDED' | 'FAILED';
  readonly source_id: string;
  readonly symbol: string;
  readonly period: string;
  readonly adjust_mode: string;
  readonly start_day: string;
  readonly end_day: string;
  readonly anchor_day: string | null;
  readonly days: readonly DataMaintDay[];
  readonly counts: Readonly<Record<string, string>>;
  readonly code: string | null;
  readonly summary: string | null;
  readonly started_us: string;
  readonly finished_us: string | null;
}

export interface DataInspectEnvelope<T> {
  readonly origin: 'data';
  readonly feed_instance: string;
  readonly run_id: string | null;
  readonly as_of_us: string;
  readonly generation: { readonly day: string | null; readonly rolls: string };
  readonly request: Readonly<Record<string, string>>;
  readonly body: T;
}

export type DataInspectReply<T> =
  | { readonly kind: 'ok'; readonly env: DataInspectEnvelope<T> }
  | {
      readonly kind: 'error';
      readonly status: number;
      readonly origin: string | null;
      readonly code: string | null;
      readonly detail: string | null;
      readonly retryAfter: string | null;
    }
  | { readonly kind: 'network' };

export const DATA_INSPECT_SUMMARY_PATH = '/api/data/inspect/summary';

export function dataMaintResultPath(opId: string): string {
  if (!DATA_MAINT_OP_ID_RE.test(opId)) throw new TypeError(`invalid data_maint operation id: ${opId}`);
  return `/api/data/inspect/maint/${opId}`;
}

let tail: Promise<unknown> = Promise.resolve();

/** Run inspection requests of this tab strictly one after another. */
function serial<T>(task: () => Promise<T>): Promise<T> {
  const run = tail.then(task, task);
  tail = run.catch(() => undefined);
  return run;
}

function str(obj: Record<string, unknown>, key: string): string | null {
  const v = obj[key];
  return typeof v === 'string' ? v : null;
}

async function getInspect<T>(
  path: string,
  isBody: (b: Record<string, unknown>) => boolean,
  signal: AbortSignal | undefined,
  fetchImpl: FetchLike,
): Promise<DataInspectReply<T>> {
  // Cancelled while queued behind another inspection: never sent.
  if (signal?.aborted) return { kind: 'network' };
  let resp: Response;
  try {
    resp = await fetchImpl(path, {
      method: 'GET',
      cache: 'no-store',
      headers: { Accept: 'application/json', 'X-QP-Web': '1' },
      signal: signal ?? null,
    });
  } catch {
    return { kind: 'network' };
  }
  let parsed: unknown;
  try {
    const text = await resp.text();
    parsed = text ? (JSON.parse(text) as unknown) : null;
  } catch {
    parsed = null;
  }
  const env = parsed !== null && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  const body = env['body'];
  if (resp.status === 200 && env['origin'] === 'data' && body !== null && typeof body === 'object' && isBody(body as Record<string, unknown>)) {
    return { kind: 'ok', env: parsed as DataInspectEnvelope<T> };
  }
  return {
    kind: 'error',
    status: resp.status,
    origin: str(env, 'origin'),
    code: resp.status === 200 ? 'E_DATA_PROTOCOL' : str(env, 'code'),
    detail: str(env, 'detail'),
    retryAfter: resp.headers.get('retry-after'),
  };
}

export function getDataInspectSummary(
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<DataInspectReply<DataInspectSummaryBody>> {
  return serial(() =>
    getInspect<DataInspectSummaryBody>(
      DATA_INSPECT_SUMMARY_PATH,
      (b) =>
        typeof b['feed_instance'] === 'string' &&
        Array.isArray(b['maint_recent']) &&
        Array.isArray(b['sources']) &&
        typeof b['history'] === 'object' &&
        typeof b['schedule'] === 'object',
      signal,
      fetchImpl,
    ),
  );
}

export function getDataMaintResult(
  opId: string,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<DataInspectReply<DataMaintResult>> {
  const path = dataMaintResultPath(opId);
  return serial(() =>
    getInspect<DataMaintResult>(path, (b) => b['op_id'] === opId && Array.isArray(b['days']), signal, fetchImpl),
  );
}

// ---------------------------------------------------------------- cache inventory and cached rows

export const INSPECT_TIERS = ['HISTORY', 'LIVE', 'STAGING', 'PREFIX'] as const;
export type InspectTier = (typeof INSPECT_TIERS)[number];
export const SERIES_PAGE_MAX = '200';
export const BLOCKS_PAGE_MAX = '400';
export const ROWS_DAYS_MAX = 366;

export interface HistorySeriesRow {
  readonly tier: 'HISTORY';
  readonly source_id: string;
  readonly symbol: string;
  readonly period: string;
  readonly adjust_mode: string;
  readonly cached_days: string;
  readonly evicted_days: string;
  readonly rows: string;
  readonly gaps: string;
  readonly first_day: string | null;
  readonly last_day: string | null;
  readonly anchor_day: string | null;
  /** 0 = next to be evicted; null for a series that only has eviction digests left. */
  readonly lru_rank: string | null;
  readonly guard: 'VERIFIED' | 'PROVISIONAL' | null;
}

export interface LiveSeriesRow {
  readonly tier: 'LIVE';
  readonly symbol: string;
  readonly period: string;
  readonly rows: string;
  readonly gaps: string;
  readonly first_start_us: string | null;
  readonly last_end_us: string | null;
  readonly min_publish_seq: string | null;
  readonly max_publish_seq: string | null;
  readonly incomplete: string;
  readonly source_changed: string;
  readonly sources: readonly string[];
  readonly takeover_us: string | null;
}

export interface StagingBlockRow {
  readonly tier: 'STAGING';
  readonly source_id: string;
  readonly symbol: string;
  readonly period: string;
  readonly adjust_mode: string;
  readonly day: string;
  readonly rows: string;
  readonly gaps: string;
  readonly digest_hex: string;
}

export interface PrefixSeriesRow {
  readonly tier: 'PREFIX';
  readonly source_id: string;
  readonly symbol: string;
  readonly period: string;
  readonly day: string;
  readonly cut_us: string;
  readonly rows: string;
  readonly gaps: string;
}

export interface SeriesRowOf {
  readonly HISTORY: HistorySeriesRow;
  readonly LIVE: LiveSeriesRow;
  readonly STAGING: StagingBlockRow;
  readonly PREFIX: PrefixSeriesRow;
}

export interface DataSeriesPage<T extends InspectTier = InspectTier> {
  readonly tier: T;
  readonly items: readonly SeriesRowOf[T][];
  readonly next_cursor: string | null;
  readonly total_matched: string;
}

export interface HistoryBlockRow {
  readonly day: string;
  readonly state: 'CACHED' | 'EVICTED';
  readonly rows: string | null;
  readonly gaps: string | null;
  readonly digest_hex: string;
  readonly anchor_day: string | null;
}

export interface DataBlocksPage {
  readonly items: readonly HistoryBlockRow[];
  readonly next_cursor: string | null;
}

export interface CachedDayMeta {
  readonly day: string;
  readonly state: 'CACHED' | 'EVICTED' | 'ABSENT' | 'STAGED';
  readonly digest_hex: string | null;
  readonly anchor_day: string | null;
  readonly rows: string | null;
  readonly gaps: string | null;
}

export interface CachedRowsBody {
  readonly tier: InspectTier;
  readonly source_id: string | null;
  readonly symbol: string;
  readonly period: string;
  readonly adjust_mode: string;
  readonly start_day: string | null;
  readonly end_day: string | null;
  readonly days: readonly CachedDayMeta[];
  readonly cut_us: string | null;
  /** Rows exactly as the cached-bar view shows them (decimal strings). */
  readonly batch: DataBarsBody['batch'];
  /** LIVE only: one publish_seq per batch row, same order. */
  readonly publish_seqs: readonly string[] | null;
}

/** Query parameters of one inspection read; undefined / '' values are left out. */
export type InspectParams = Readonly<Record<string, string | undefined>>;

export function dataInspectPath(kind: 'series' | 'blocks' | 'rows', params: InspectParams): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== '') q.set(k, v);
  const qs = q.toString();
  return `/api/data/inspect/${kind}${qs ? `?${qs}` : ''}`;
}

export function getDataInspectSeries<T extends InspectTier>(
  tier: T,
  params: InspectParams,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<DataInspectReply<DataSeriesPage<T>>> {
  const path = dataInspectPath('series', { tier, ...params });
  return serial(() =>
    getInspect<DataSeriesPage<T>>(path, (b) => b['tier'] === tier && Array.isArray(b['items']), signal, fetchImpl),
  );
}

export function getDataInspectBlocks(
  params: InspectParams,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<DataInspectReply<DataBlocksPage>> {
  const path = dataInspectPath('blocks', params);
  return serial(() => getInspect<DataBlocksPage>(path, (b) => Array.isArray(b['items']), signal, fetchImpl));
}

export function getDataInspectRows(
  tier: InspectTier,
  params: InspectParams,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<DataInspectReply<CachedRowsBody>> {
  const path = dataInspectPath('rows', { tier, ...params });
  return serial(() =>
    getInspect<CachedRowsBody>(
      path,
      (b) => {
        const batch = b['batch'];
        return b['tier'] === tier && Array.isArray(b['days']) && batch !== null && typeof batch === 'object' && Array.isArray((batch as Record<string, unknown>)['rows']);
      },
      signal,
      fetchImpl,
    ),
  );
}
