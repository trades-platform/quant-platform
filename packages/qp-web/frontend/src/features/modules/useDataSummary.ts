import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useView } from '@/hooks/useRealtime';
import { getDataInspectSummary, type DataInspectSummaryBody } from '@/lib/api';
import { cmpDec } from '@/lib/num';
import { parseRetryAfterMs } from '@/lib/time';
import type { LongOperationRow, OperationsData } from '@/types/wire';

/** Auto-refresh period of the inspection summary while the page is visible. */
export const SUMMARY_REFRESH_MS = 10_000;

export interface DataSummaryState {
  /**
   * `loading`: a read is in flight (the last snapshot stays readable meanwhile); `ok`: the last
   * read succeeded; `error`: the last read failed (`body` is then the last good snapshot, if any).
   */
  readonly phase: 'loading' | 'ok' | 'error';
  readonly body: DataInspectSummaryBody | null;
  readonly asOfUs: string | null;
  readonly errorCode: string | null;
  readonly refresh: () => void;
}

/** A manually triggered `E_VIEW_PENDING` (another inspection in flight / rate limit) is re-read at most this often. */
const PENDING_RETRIES = 3;

interface Answer {
  readonly key: string;
  readonly body: DataInspectSummaryBody | null;
  readonly asOfUs: string | null;
  readonly errorCode: string | null;
}

/** data_maint long operations, active ones first, then newest update first. */
export function dataMaintOps(items: readonly LongOperationRow[] | undefined): LongOperationRow[] {
  const active = (o: LongOperationRow) => (o.state === 'ACCEPTED' || o.state === 'RUNNING' ? 0 : 1);
  return (items ?? [])
    .filter((o) => o.action === 'data_maint')
    .sort((a, b) => active(a) - active(b) || cmpDec(b.updated_us, a.updated_us));
}

function pageVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState === 'visible';
}

export interface DataSummaryOptions {
  /** Re-read every `autoRefreshMs` while the page is visible (and once when it becomes visible again). */
  readonly autoRefreshMs?: number | null;
}

/**
 * One qp-data inspection summary, read on mount, on `refresh()`, whenever a data_maint long operation appears or
 * changes state in the `operations` view, and (with `autoRefreshMs`) periodically while the page is visible.
 * An automatic read refused with `503 E_VIEW_PENDING` is skipped silently (the last snapshot stays, no error); a
 * manual or event-driven one is re-read after `Retry-After`, a few times at most. A failed read keeps the last good
 * snapshot readable and reports the failure in `errorCode`.
 */
export function useDataSummary({ autoRefreshMs = null }: DataSummaryOptions = {}): DataSummaryState {
  const ops = useView<OperationsData>('operations');
  const trigger = useMemo(
    () => dataMaintOps(ops.data?.items).map((o) => `${o.operation_id}:${o.state}:${o.phase}`).join('|'),
    [ops.data],
  );
  const [nonce, setNonce] = useState(0);
  const [tick, setTick] = useState(0);
  const key = `${nonce}#${tick}#${trigger}`;
  const [answer, setAnswer] = useState<Answer | null>(null);
  const pendingRetries = useRef(0);
  const autoRead = useRef(false);

  useEffect(() => {
    if (autoRefreshMs === null) return undefined;
    const bump = () => {
      if (!pageVisible()) return;
      autoRead.current = true;
      setTick((t) => t + 1);
    };
    const timer = setInterval(bump, autoRefreshMs);
    const onVisible = () => {
      if (pageVisible()) bump();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [autoRefreshMs]);

  useEffect(() => {
    const auto = autoRead.current;
    autoRead.current = false;
    const ctl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;
    void getDataInspectSummary(ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      if (r.kind === 'error' && r.code === 'E_VIEW_PENDING') {
        if (auto) {
          setAnswer((prev) => (prev === null ? prev : { ...prev, key }));
          return;
        }
        if (pendingRetries.current < PENDING_RETRIES) {
          pendingRetries.current += 1;
          setAnswer((prev) => (prev?.body ? { ...prev, key } : prev));
          timer = setTimeout(() => setNonce((n) => n + 1), parseRetryAfterMs(r.retryAfter));
          return;
        }
      }
      pendingRetries.current = 0;
      setAnswer((prev) =>
        r.kind === 'ok'
          ? { key, body: r.env.body, asOfUs: r.env.as_of_us, errorCode: null }
          : {
              key,
              body: prev?.body ?? null,
              asOfUs: prev?.asOfUs ?? null,
              errorCode: r.kind === 'network' ? 'E_NETWORK' : (r.code ?? `HTTP ${r.status}`),
            },
      );
    });
    return () => {
      ctl.abort();
      if (timer !== null) clearTimeout(timer);
    };
  }, [key]);

  const refresh = useCallback(() => setNonce((n) => n + 1), []);
  const loading = answer === null || answer.key !== key;
  return {
    phase: loading ? 'loading' : answer.errorCode === null ? 'ok' : 'error',
    body: answer?.body ?? null,
    asOfUs: answer?.asOfUs ?? null,
    errorCode: answer?.errorCode ?? null,
    refresh,
  };
}
