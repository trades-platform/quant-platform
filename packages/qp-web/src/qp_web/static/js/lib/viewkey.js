// Canonical viewKey builder, byte-identical to qp_web.views.canonical_key: parameter names ascending, values
// percent-encoded except RFC 3986 unreserved characters, upper-case hex, %20 for space. Callers pass only
// non-default parameters (the server rejects keys that spell out defaults).

function enc(text) {
  return encodeURIComponent(text).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
}

export function viewKey(name, params = {}) {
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

export function viewPath(key) {
  const [name, query] = key.split('?');
  return `/api/views/${name}${query ? `?${query}` : ''}`;
}

const READ_THROUGH_ONLY = new Set(['config_blob', 'strategy_generations']);

/** Mirrors the server registry: cursor pages and blob/generation reads are read-through only (never subscribed). */
export function isSubscribable(key) {
  const [name, query = ''] = key.split('?');
  if (READ_THROUGH_ONLY.has(name)) return false;
  return !query.split('&').some((p) => p.startsWith('before=') || p.startsWith('after='));
}
