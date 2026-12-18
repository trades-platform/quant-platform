import type { ColumnDef, Row, SortingFn, SortingState } from '@tanstack/react-table';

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
 * Uses exact BigInt comparison; null/undefined/invalid values sink to the bottom when ascending. TanStack negates
 * the result for a descending column, so tables must apply `withDecNullsLast` to keep them at the bottom there too.
 */
export function decSortingFn<TData>(rowA: Row<TData>, rowB: Row<TData>, columnId: string): number {
  const rawA: unknown = rowA.getValue(columnId);
  const rawB: unknown = rowB.getValue(columnId);
  return cmpDecNullable(
    typeof rawA === 'string' ? rawA : null,
    typeof rawB === 'string' ? rawB : null,
  );
}

/**
 * `decSortingFn` for a column sorted in a known direction: a missing value is pre-inverted when descending so that,
 * after TanStack negates the result, it still lands at the bottom. Values compare exactly as in `decSortingFn`.
 */
export function decSortingFnNullsLast<TData>(desc: boolean): SortingFn<TData> {
  return (rowA, rowB, columnId) => {
    const rawA: unknown = rowA.getValue(columnId);
    const rawB: unknown = rowB.getValue(columnId);
    const a = asDec(typeof rawA === 'string' ? rawA : null);
    const b = asDec(typeof rawB === 'string' ? rawB : null);
    if (a === null && b === null) return 0;
    if (a === null || b === null) {
      const nullLast = a === null ? 1 : -1;
      return desc ? -nullLast : nullLast;
    }
    return cmpDec(a, b);
  };
}

/**
 * Rewrite every column (including grouped ones) that sorts with `decSortingFn` so that null/invalid values stay at
 * the bottom in both directions. Recompute whenever the sorting state changes.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function withDecNullsLast<TData>(columns: readonly ColumnDef<TData, any>[], sorting: SortingState): ColumnDef<TData, any>[] {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  return columns.map((col): ColumnDef<TData, any> => {
    if ('columns' in col && Array.isArray(col.columns)) {
      return { ...col, columns: withDecNullsLast(col.columns, sorting) };
    }
    if (col.sortingFn !== decSortingFn) return col;
    const id =
      col.id ?? ('accessorKey' in col && typeof col.accessorKey === 'string' ? col.accessorKey.replaceAll('.', '_') : undefined);
    const desc = id !== undefined && sorting.some((s) => s.id === id && s.desc);
    return { ...col, sortingFn: decSortingFnNullsLast<TData>(desc) };
  });
}
