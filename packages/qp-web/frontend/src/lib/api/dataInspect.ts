// GET /api/data/inspect/{summary, maint/<op_id>}: read-only qp-data inspection (cache direct, never a read-through).
// Requests from this tab are single-flight (one at a time, in order): qp-web keeps at most one inspector connection
// and answers 503 E_VIEW_PENDING to a second one. Never polled on a timer, never retried. Integers arrive as decimal
// strings. Always sends X-QP-Web: 1 and cache: 'no-store'.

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

export interface DataInspectSourceDetail {
  readonly source_id: string;
  readonly role: 'SIGNAL' | 'REFERENCE';
  readonly bound_signal: boolean;
  readonly fallback: boolean;
  readonly caps: { readonly heavy_gate: boolean; readonly supported_adjust_modes: readonly string[] };
}

/** The fields of `DataInspectSummary` the console reads (the body carries more). */
export interface DataInspectSummaryBody {
  readonly feed_instance: string;
  readonly run_id: string;
  readonly day: string | null;
  readonly bound_signal_source: string | null;
  readonly sources: readonly DataInspectSourceDetail[];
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
      (b) => typeof b['feed_instance'] === 'string' && Array.isArray(b['maint_recent']) && Array.isArray(b['sources']),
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
