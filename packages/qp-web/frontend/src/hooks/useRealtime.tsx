import { createContext, useContext, useEffect, useSyncExternalStore, type ReactNode } from 'react';

import { RealtimeEngine, type ClockSnap, type LinkSnap, type ViewSlot } from '@/lib/realtime';

const EngineCtx = createContext<RealtimeEngine | null>(null);

export function RealtimeProvider({ engine, children }: { engine: RealtimeEngine; children: ReactNode }) {
  useEffect(() => {
    engine.start();
    return () => engine.stop();
  }, [engine]);
  return <EngineCtx.Provider value={engine}>{children}</EngineCtx.Provider>;
}

export function useEngine(): RealtimeEngine {
  const ctx = useContext(EngineCtx);
  if (!ctx) throw new Error('useEngine must be used inside RealtimeProvider');
  return ctx;
}

export function useLink(): LinkSnap {
  const engine = useEngine();
  return useSyncExternalStore(engine.subscribeLink, engine.getLinkSnapshot);
}

export function useClock(): ClockSnap {
  const engine = useEngine();
  return useSyncExternalStore(engine.subscribeClock, engine.getClockSnapshot);
}

const EMPTY_SLOT: ViewSlot = Object.freeze({
  key: '',
  status: 'loading',
  data: undefined,
  meta: null,
  ver: null,
  stale: true,
  staleReason: null,
  errorCode: null,
  fence: 0,
  etag: null,
  subscription: 'pending',
  accepted: false,
});

export function useView<T = unknown>(key: string | null): ViewSlot<T> {
  const engine = useEngine();
  useEffect(() => {
    if (key === null) return undefined;
    return engine.retain(key);
  }, [engine, key]);

  return useSyncExternalStore(
    (cb) => (key === null ? () => {} : engine.subscribeView(key, cb)),
    () => (key === null ? (EMPTY_SLOT as ViewSlot<T>) : engine.getViewSnapshot<T>(key)),
  );
}
