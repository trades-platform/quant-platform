// Canonical viewKey builder, byte-identical to qp_web.views.canonical_key:
// parameter names ascending, defaults omitted by callers, values percent-encoded
// except RFC 3986 unreserved characters (-._~), upper-case hex, %20 for space.

export type ViewPriority = 'P0' | 'P1' | 'P2';

export type ViewParamValue = string | boolean | null | undefined;
export type ViewParams = Readonly<Record<string, ViewParamValue>>;

function enc(text: string): string {
  return encodeURIComponent(text).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
}

export function viewKey(name: string, params: ViewParams = {}): string {
  const parts = Object.keys(params)
    .filter((k) => params[k] !== undefined && params[k] !== null)
    .sort()
    .map((k) => {
      const v = params[k];
      const text = typeof v === 'boolean' ? (v ? 'true' : 'false') : String(v);
      return `${enc(k)}=${enc(text)}`;
    });
  return parts.length === 0 ? name : `${name}?${parts.join('&')}`;
}

export function viewPath(key: string): string {
  const idx = key.indexOf('?');
  if (idx < 0) return `/api/views/${key}`;
  return `/api/views/${key.slice(0, idx)}?${key.slice(idx + 1)}`;
}

const READ_THROUGH_ONLY = new Set(['config_blob', 'strategy_generations']);

/** Mirrors qp_web.views: cursor pages and blob/generation reads are read-through only (never subscribed). */
export function isSubscribable(key: string): boolean {
  const idx = key.indexOf('?');
  const name = idx < 0 ? key : key.slice(0, idx);
  const query = idx < 0 ? '' : key.slice(idx + 1);
  if (READ_THROUGH_ONLY.has(name)) return false;
  if (!query) return true;
  return !query.split('&').some((p) => p.startsWith('before=') || p.startsWith('after='));
}

const VIEW_PRIORITY_MAP: Readonly<Record<string, ViewPriority>> = Object.freeze({
  runtime_info: 'P0',
  account_gates: 'P1',
  barriers: 'P1',
  risk_and_queues: 'P1',
  operation: 'P1',
  operations: 'P1',
  strategy_sessions: 'P1',
  resume_preview: 'P1',
});

export function viewPriority(key: string): ViewPriority {
  const idx = key.indexOf('?');
  const name = idx < 0 ? key : key.slice(0, idx);
  return VIEW_PRIORITY_MAP[name] ?? 'P2';
}

export function viewPriorityRank(key: string): 0 | 1 | 2 {
  const p = viewPriority(key);
  return p === 'P0' ? 0 : p === 'P1' ? 1 : 2;
}
