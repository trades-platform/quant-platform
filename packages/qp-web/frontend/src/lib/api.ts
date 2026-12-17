export function viewPath(key: string): string {
  const idx = key.indexOf('?');
  if (idx < 0) return `/api/views/${key}`;
  return `/api/views/${key.slice(0, idx)}?${key.slice(idx + 1)}`;
}

export function buildViewKey(name: string, params?: Record<string, string | boolean | null | undefined>): string {
  if (!params) return name;
  const parts: string[] = [];
  for (const k of Object.keys(params).sort()) {
    const v = params[k];
    if (v === null || v === undefined) continue;
    const text = typeof v === 'boolean' ? (v ? 'true' : 'false') : v;
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(text)}`);
  }
  return parts.length === 0 ? name : `${name}?${parts.join('&')}`;
}

export async function getJson<T>(path: string, signal?: AbortSignal): Promise<{ status: number; body: T | null }> {
  try {
    const resp = await fetch(path, {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: signal ?? null,
    });
    const body = (await resp.json().catch(() => null)) as T | null;
    return { status: resp.status, body };
  } catch {
    return { status: 0, body: null };
  }
}

export async function postJson<T>(
  path: string,
  payload: unknown,
  signal?: AbortSignal,
): Promise<{ status: number; body: T | null }> {
  try {
    const resp = await fetch(path, {
      method: 'POST',
      cache: 'no-store',
      headers: {
        'Content-Type': 'application/json',
        'X-QP-Web': '1',
        Accept: 'application/json',
      },
      body: JSON.stringify(payload),
      signal: signal ?? null,
    });
    const body = (await resp.json().catch(() => null)) as T | null;
    return { status: resp.status, body };
  } catch {
    return { status: 0, body: null };
  }
}
