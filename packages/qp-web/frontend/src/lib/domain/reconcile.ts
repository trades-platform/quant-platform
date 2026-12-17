// Row reconciliation helper for DataTable (§4.5):
// Reuses existing row object references by business rowId whenever row content is unchanged,
// enabling React.memo(Row) to skip re-renders on unrelated updates.

function defaultRowEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!defaultRowEqual(a[i], b[i])) return false;
    }
    return true;
  }
  const ra = a as Record<string, unknown>;
  const rb = b as Record<string, unknown>;
  const ka = Object.keys(ra);
  const kb = Object.keys(rb);
  if (ka.length !== kb.length) return false;
  for (const k of ka) {
    if (!(k in rb)) return false;
    if (!defaultRowEqual(ra[k], rb[k])) return false;
  }
  return true;
}

/**
 * Reconcile incoming rows against previous rows using business `getRowId`.
 * Unchanged rows retain their previous object reference; if the entire list is unchanged
 * in order and content, returns `prev` itself.
 */
export function reconcileRows<T>(
  prev: readonly T[],
  next: readonly T[],
  getRowId: (row: T) => string,
  isEqual: (a: T, b: T) => boolean = defaultRowEqual,
): readonly T[] {
  if (prev === next) return prev;
  const prevById = new Map<string, T>();
  for (const row of prev) prevById.set(getRowId(row), row);

  let allSame = prev.length === next.length;
  const result: T[] = new Array<T>(next.length);

  for (let i = 0; i < next.length; i += 1) {
    const incoming = next[i] as T;
    const id = getRowId(incoming);
    const existing = prevById.get(id);
    const chosen = existing !== undefined && isEqual(existing, incoming) ? existing : incoming;
    result[i] = chosen;
    if (allSame && prev[i] !== chosen) allSame = false;
  }

  return allSame ? prev : result;
}
