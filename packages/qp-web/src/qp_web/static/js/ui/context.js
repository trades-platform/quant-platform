import { createContext, useContext, useEffect, useReducer, useState } from '../lib/preact.js';

export const ConnContext = createContext(null);

export function useConn() {
  return useContext(ConnContext);
}

/** Connection snapshot (liveness, meta, capabilities); re-renders on every published change. */
export function useSnapshot() {
  const conn = useConn();
  const [snap, setSnap] = useState(() => conn.snapshot());
  useEffect(() => conn.subscribe(setSnap), [conn]);
  return snap;
}

/** Subscribe to one view key for the lifetime of the component; `key === null` means "not needed yet". */
export function useView(key) {
  const conn = useConn();
  const [, force] = useReducer((n) => n + 1, 0);
  useEffect(() => {
    if (key === null) return undefined;
    const release = conn.useKey(key);
    const unlisten = conn.store.subscribe(force);
    const unsnap = conn.subscribe(force);
    return () => {
      release();
      unlisten();
      unsnap();
    };
  }, [conn, key]);
  if (key === null) return { state: 'NOT_LOADED', data: undefined, meta: null, key };
  return { ...conn.view(key), key };
}
