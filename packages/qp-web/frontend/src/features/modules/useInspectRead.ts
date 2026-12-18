import { useCallback, useEffect, useState } from 'react';

import type { DataInspectEnvelope, DataInspectReply } from '@/lib/api';

export interface InspectRead<T> {
  /** `idle`: nothing asked; `loading`: in flight (a previous answer to the same request stays readable). */
  readonly phase: 'idle' | 'loading' | 'ok' | 'error';
  /** The last good answer to this exact request (kept, framed STALE, when a re-read fails). */
  readonly env: DataInspectEnvelope<T> | null;
  readonly errorCode: string | null;
  readonly detail: string | null;
  readonly reload: () => void;
}

interface Answer<T> {
  readonly key: string;
  readonly env: DataInspectEnvelope<T> | null;
  readonly errorCode: string | null;
  readonly detail: string | null;
}

/**
 * One on-demand inspection read keyed by its request path (`null` = nothing to read). Read when the key changes and
 * on `reload()`; never on a timer. A failed re-read of the same request keeps the last answer; a different request
 * never shows another request's rows.
 */
export function useInspectRead<T>(
  path: string | null,
  load: (signal: AbortSignal) => Promise<DataInspectReply<T>>,
): InspectRead<T> {
  const [nonce, setNonce] = useState(0);
  const [answer, setAnswer] = useState<Answer<T> | null>(null);
  const key = path === null ? null : `${nonce}#${path}`;
  useEffect(() => {
    if (key === null || path === null) return undefined;
    const ctl = new AbortController();
    void load(ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      setAnswer((prev) => {
        const kept = prev !== null && prev.key.endsWith(`#${path}`) ? prev.env : null;
        if (r.kind === 'ok') return { key, env: r.env, errorCode: null, detail: null };
        if (r.kind === 'network') return { key, env: kept, errorCode: 'E_NETWORK', detail: null };
        return { key, env: kept, errorCode: r.code ?? `HTTP ${r.status}`, detail: r.detail };
      });
    });
    return () => ctl.abort();
    // `load` is rebuilt every render; the request is fully described by `path`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  if (path === null) return { phase: 'idle', env: null, errorCode: null, detail: null, reload };
  const sameRequest = answer !== null && answer.key.endsWith(`#${path}`);
  const current = answer !== null && answer.key === key;
  return {
    phase: !current ? 'loading' : answer.errorCode === null ? 'ok' : 'error',
    env: sameRequest ? answer.env : null,
    errorCode: current ? answer.errorCode : null,
    detail: current ? answer.detail : null,
    reload,
  };
}
