import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useView } from '@/hooks/useRealtime';
import { getDataInspectSummary, type DataInspectSummaryBody } from '@/lib/api';
import { cmpDec } from '@/lib/num';
import { parseRetryAfterMs } from '@/lib/time';
import type { LongOperationRow, OperationsData } from '@/types/wire';

export interface DataSummaryState {
  /** `loading` also while a refresh is in flight (the last answer stays readable meanwhile); `idle`: not needed. */
  readonly phase: 'idle' | 'loading' | 'ok' | 'error';
  readonly body: DataInspectSummaryBody | null;
  readonly asOfUs: string | null;
  readonly errorCode: string | null;
  readonly refresh: () => void;
}

/** `E_VIEW_PENDING` (another inspection in flight / rate limit) is transient: re-read at most this many times. */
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

/**
 * One qp-data inspection summary, read on mount, on `refresh()`, and whenever a data_maint long operation appears
 * or changes state in the `operations` view (so the bound source and the per-op briefs follow the operations the
 * operator sees). Never on a timer. With `onlyWithOps` nothing is read while there is no data_maint operation.
 * A transient `503 E_VIEW_PENDING` keeps the last answer and is re-read after `Retry-After` (a few times at most).
 */
export function useDataSummary({ onlyWithOps = false }: { onlyWithOps?: boolean } = {}): DataSummaryState {
  const ops = useView<OperationsData>('operations');
  const trigger = useMemo(
    () => dataMaintOps(ops.data?.items).map((o) => `${o.operation_id}:${o.state}:${o.phase}`).join('|'),
    [ops.data],
  );
  const [nonce, setNonce] = useState(0);
  const idle = onlyWithOps && trigger === '';
  const key = `${nonce}#${trigger}`;
  const [answer, setAnswer] = useState<Answer | null>(null);
  const pendingRetries = useRef(0);
  useEffect(() => {
    if (idle) return undefined;
    const ctl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;
    void getDataInspectSummary(ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      if (r.kind === 'error' && r.code === 'E_VIEW_PENDING' && pendingRetries.current < PENDING_RETRIES) {
        pendingRetries.current += 1;
        setAnswer((prev) => (prev?.body ? { ...prev, key } : prev));
        timer = setTimeout(() => setNonce((n) => n + 1), parseRetryAfterMs(r.retryAfter));
        return;
      }
      pendingRetries.current = 0;
      setAnswer(
        r.kind === 'ok'
          ? { key, body: r.env.body, asOfUs: r.env.as_of_us, errorCode: null }
          : { key, body: null, asOfUs: null, errorCode: r.kind === 'network' ? 'E_NETWORK' : (r.code ?? `HTTP ${r.status}`) },
      );
    });
    return () => {
      ctl.abort();
      if (timer !== null) clearTimeout(timer);
    };
  }, [key, idle]);
  const refresh = useCallback(() => setNonce((n) => n + 1), []);
  const loading = answer === null || answer.key !== key;
  return {
    phase: idle ? 'idle' : loading ? 'loading' : answer.errorCode === null ? 'ok' : 'error',
    body: answer?.body ?? null,
    asOfUs: answer?.asOfUs ?? null,
    errorCode: answer?.errorCode ?? null,
    refresh,
  };
}
