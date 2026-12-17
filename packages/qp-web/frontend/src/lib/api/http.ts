// Same-origin HTTP client for qp-web (§4.3).
// - getView: supports If-None-Match (ETag), QP-Read: fresh, and 304 header extraction.
// - postJson: always sends X-QP-Web: 1, Content-Type: application/json, cache: 'no-store',
//   serializes via wireJson (rejects raw JS numbers), and never retries.

import { wireJson } from '@/lib/json';
import type { ApiEnvelope, ViewEnvelope } from '@/types/wire';

export interface NotModifiedHeaders {
  readonly cacheEpoch: string | null;
  readonly ver: string | null;
  readonly asOfUs: string | null;
  readonly stale: boolean | null;
}

export type ViewReply<T = unknown> =
  | { readonly kind: 'ok'; readonly status: 200; readonly envelope: ViewEnvelope<T>; readonly etag: string | null }
  | {
      readonly kind: 'not-modified';
      readonly status: 304;
      readonly headers: NotModifiedHeaders;
      readonly etag: string | null;
    }
  | {
      readonly kind: 'error';
      readonly status: number;
      readonly env: ApiEnvelope | null;
      readonly retryAfter: string | null;
    }
  | { readonly kind: 'network'; readonly status: 0; readonly aborted: boolean };

export interface GetViewOptions {
  readonly etag?: string | null | undefined;
  readonly fresh?: boolean | undefined;
  readonly signal?: AbortSignal | undefined;
}

export interface JsonReply<T = unknown> {
  readonly http: number | null;
  readonly body: T | null;
  readonly retryAfter: string | null;
}

export interface PostReply {
  readonly http: number | null;
  readonly env: ApiEnvelope | null;
}

export type FetchLike = typeof fetch;

/** Safe JSON.parse wrapper for SSE frames and HTTP bodies (lives in allowed src/lib/api/**). */
export function parseApiJson(raw: string): unknown {
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
}

function parseStaleHeader(raw: string | null): boolean | null {
  if (raw === 'true') return true;
  if (raw === 'false') return false;
  return null;
}

async function readJsonSafe(resp: Response): Promise<unknown> {
  try {
    const text = await resp.text();
    if (!text) return null;
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

export async function getView<T = unknown>(
  path: string,
  opts: GetViewOptions = {},
  fetchImpl: FetchLike = fetch,
): Promise<ViewReply<T>> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (opts.etag) headers['If-None-Match'] = opts.etag;
  if (opts.fresh) headers['QP-Read'] = 'fresh';

  let resp: Response;
  try {
    resp = await fetchImpl(path, {
      method: 'GET',
      cache: 'no-store',
      headers,
      signal: opts.signal ?? null,
    });
  } catch (err) {
    const aborted = err instanceof DOMException && err.name === 'AbortError';
    return { kind: 'network', status: 0, aborted };
  }

  const etag = resp.headers.get('etag');
  if (resp.status === 304) {
    return {
      kind: 'not-modified',
      status: 304,
      etag,
      headers: {
        cacheEpoch: resp.headers.get('qp-cache-epoch'),
        ver: resp.headers.get('qp-view-ver'),
        asOfUs: resp.headers.get('qp-as-of-us'),
        stale: parseStaleHeader(resp.headers.get('qp-stale')),
      },
    };
  }

  const parsed = await readJsonSafe(resp);
  if (resp.status === 200 && parsed !== null && typeof parsed === 'object') {
    return { kind: 'ok', status: 200, envelope: parsed as ViewEnvelope<T>, etag };
  }

  return {
    kind: 'error',
    status: resp.status,
    env: parsed !== null && typeof parsed === 'object' ? (parsed as ApiEnvelope) : null,
    retryAfter: resp.headers.get('retry-after'),
  };
}

export async function getJson<T = unknown>(
  path: string,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<JsonReply<T>> {
  let resp: Response;
  try {
    resp = await fetchImpl(path, {
      method: 'GET',
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: signal ?? null,
    });
  } catch {
    return { http: null, body: null, retryAfter: null };
  }
  const parsed = await readJsonSafe(resp);
  return {
    http: resp.status,
    body: parsed as T | null,
    retryAfter: resp.headers.get('retry-after'),
  };
}

export async function postJson(
  path: `/api/${string}`,
  body: unknown,
  signal?: AbortSignal,
  fetchImpl: FetchLike = fetch,
): Promise<PostReply> {
  const serialized = wireJson(body);
  let resp: Response;
  try {
    resp = await fetchImpl(path, {
      method: 'POST',
      cache: 'no-store',
      headers: {
        'Content-Type': 'application/json',
        'X-QP-Web': '1',
        Accept: 'application/json',
      },
      body: serialized,
      signal: signal ?? null,
    });
  } catch {
    return { http: null, env: null };
  }
  const parsed = await readJsonSafe(resp);
  return {
    http: resp.status,
    env: parsed !== null && typeof parsed === 'object' ? (parsed as ApiEnvelope) : null,
  };
}
