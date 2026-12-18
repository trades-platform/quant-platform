// GET/POST /api/web/settings: Tier 1 qp-web settings (<qp_home>/web/settings.json). Saves are compare-and-swap on
// `expected_etag` (409 E_CONFLICT carries the current etag) and never retried.

import type { BarPeriod, DataAdjustMode } from './dataBars';
import { getJson, postJson } from './http';

export interface WebSettings {
  readonly gateway_url: string | null;
  readonly bars_default_count: string | null;
  readonly bars_default_period: BarPeriod | null;
  readonly bars_default_adjust: DataAdjustMode | null;
  readonly explorer_symbols: readonly string[];
}

export interface WebSettingsDoc {
  readonly etag: string;
  readonly settings: WebSettings;
  readonly updated_us: string | null;
  readonly load_error: string | null;
  readonly fallback: { readonly gateway_url: string | null };
}

export type SettingsFailure = {
  readonly ok: false;
  readonly http: number | null;
  readonly code: string;
  readonly field: string | null;
  readonly etag: string | null;
};

export type SettingsReply<T> = { readonly ok: true; readonly value: T } | SettingsFailure;

type Rec = Readonly<Record<string, unknown>>;
const isRec = (v: unknown): v is Rec => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === 'string' && v.length > 0 ? v : null);

export function settingsFailure(http: number | null, body: unknown): SettingsFailure {
  const b = isRec(body) ? body : {};
  return {
    ok: false,
    http,
    code: str(b['code']) ?? (http === null ? 'E_NETWORK' : `HTTP_${http}`),
    field: str(b['field']),
    etag: str(b['etag']),
  };
}

function asSettingsDoc(body: unknown): WebSettingsDoc | null {
  if (!isRec(body) || typeof body['etag'] !== 'string' || !isRec(body['settings'])) return null;
  if (!Array.isArray(body['settings']['explorer_symbols'])) return null;
  return body as unknown as WebSettingsDoc;
}

export async function fetchWebSettings(signal?: AbortSignal): Promise<SettingsReply<WebSettingsDoc>> {
  const r = await getJson<unknown>('/api/web/settings', signal);
  const doc = r.http === 200 ? asSettingsDoc(r.body) : null;
  return doc ? { ok: true, value: doc } : settingsFailure(r.http, r.body);
}

export async function saveWebSettings(expectedEtag: string, settings: WebSettings): Promise<SettingsReply<WebSettingsDoc>> {
  const r = await postJson('/api/web/settings', { expected_etag: expectedEtag, settings });
  const doc = r.http === 200 ? asSettingsDoc(r.env) : null;
  return doc ? { ok: true, value: doc } : settingsFailure(r.http, r.env);
}

