import type { Row } from '@tanstack/react-table';

import { asDec, cmpDec, type DecStr } from './dec';

/** Compare nullable canonical decimal strings via BigInt; null/undefined sink to bottom. */
export function cmpDecNullable(
  a: DecStr | string | null | undefined,
  b: DecStr | string | null | undefined,
): -1 | 0 | 1 {
  const da = asDec(a);
  const db = asDec(b);
  if (da === null && db === null) return 0;
  if (da === null) return 1;
  if (db === null) return -1;
  return cmpDec(da, db);
}

/**
 * TanStack Table v8 SortingFn for decimal-string numeric columns.
 * Uses exact BigInt comparison; null/undefined/invalid values sink to the bottom.
 */
export function decSortingFn<TData>(rowA: Row<TData>, rowB: Row<TData>, columnId: string): number {
  const rawA: unknown = rowA.getValue(columnId);
  const rawB: unknown = rowB.getValue(columnId);
  return cmpDecNullable(
    typeof rawA === 'string' ? rawA : null,
    typeof rawB === 'string' ? rawB : null,
  );
}
