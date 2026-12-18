// GET /api/data/bars: the read-only cached-bar view. One manual query = one request; never polled or retried.
// Always sends X-QP-Web: 1 (the route refuses requests without it) and cache: 'no-store'.

import type { FetchLike } from './http';
import { inspectorSerial } from './inspectorQueue';

export const BAR_PERIODS = ['1m', '5m', '15m', '30m', '60m', '120m', '1d'] as const;
export type BarPeriod = (typeof BAR_PERIODS)[number];
export const DATA_ADJUST_MODES = ['NONE', 'FRONT_RATIO'] as const;
export type DataAdjustMode = (typeof DATA_ADJUST_MODES)[number];
export const BARS_COUNT_MAX = '500';

export type DataBarsQuery =
  | {
      readonly mode: 'bars';
      readonly symbol: string;
      readonly period: BarPeriod;
      readonly adjustMode: DataAdjustMode;
      readonly count: string;
    }
  | {
      readonly mode: 'history';
      readonly symbol: string;
      readonly period: BarPeriod;
      readonly adjustMode: DataAdjustMode;
      readonly startUs: string;
      readonly endUs: string;
    };

export interface DataBarRow {
  readonly bar_start_us: string;
  readonly bar_end_us: string;
  readonly open_e4: string;
  readonly high_e4: string;
  readonly low_e4: string;
  readonly close_e4: string;
  readonly volume: string;
  readonly amount_e4: string;
  readonly final: boolean;
  readonly complete: boolean;
  readonly source_changed: boolean;
  readonly source: string;
  readonly derivation: string;
}

export interface DataBarSegment {
  readonly start_idx: string;
  readonly end_idx: string;
  readonly source: string;
  readonly derivation: string;
}

export interface DataBarsBody {
  readonly origin: 'data';
  readonly feed_instance: string;
  readonly run_id: string | null;
  readonly request: Readonly<Record<string, string>>;
  readonly batch: {
    readonly symbol: string;
    readonly period: string;
    readonly adjust_mode: DataAdjustMode;
    readonly anchor_day: string | null;
    readonly rows: readonly DataBarRow[];
    readonly segments: readonly DataBarSegment[];
    readonly gaps: readonly (readonly [string, string])[];
  };
}

export type DataBarsReply =
  | { readonly kind: 'ok'; readonly body: DataBarsBody }
  | {
      readonly kind: 'error';
      readonly status: number;
      readonly origin: string | null;
      readonly code: string | null;
      readonly detail: string | null;
      readonly field: string | null;
      readonly retryAfter: string | null;
    }
  | { readonly kind: 'network' };

export function dataBarsPath(q: DataBarsQuery): `/api/data/bars?${string}` {
  const p = new URLSearchParams({ mode: q.mode, symbol: q.symbol, period: q.period, adjust_mode: q.adjustMode });
  if (q.mode === 'bars') p.set('count', q.count);
  else {
    p.set('start_us', q.startUs);
    p.set('end_us', q.endUs);
  }
  return `/api/data/bars?${p.toString()}`;
}

function str(obj: Record<string, unknown>, key: string): string | null {
  const v = obj[key];
  return typeof v === 'string' ? v : null;
}

function isBody(v: unknown): v is DataBarsBody {
  if (v === null || typeof v !== 'object') return false;
  const batch = (v as Record<string, unknown>)['batch'];
  return batch !== null && typeof batch === 'object' && Array.isArray((batch as Record<string, unknown>)['rows']);
}

export function getDataBars(q: DataBarsQuery, signal?: AbortSignal, fetchImpl: FetchLike = fetch): Promise<DataBarsReply> {
  // Shares the tab's inspector queue with the inspection reads (one qp-data inspector connection at a time).
  return inspectorSerial(() => fetchDataBars(q, signal, fetchImpl));
}

async function fetchDataBars(q: DataBarsQuery, signal: AbortSignal | undefined, fetchImpl: FetchLike): Promise<DataBarsReply> {
  if (signal?.aborted) return { kind: 'network' };
  let resp: Response;
  try {
    resp = await fetchImpl(dataBarsPath(q), {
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
  if (resp.status === 200 && isBody(parsed)) return { kind: 'ok', body: parsed };
  const env = parsed !== null && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  return {
    kind: 'error',
    status: resp.status,
    origin: str(env, 'origin'),
    code: resp.status === 200 ? 'E_DATA_PROTOCOL' : str(env, 'code'),
    detail: str(env, 'detail'),
    field: str(env, 'field'),
    retryAfter: resp.headers.get('retry-after'),
  };
}
