import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type Row,
  type RowData,
  type SortingState,
} from '@tanstack/react-table';
import { useVirtualizer } from '@tanstack/react-virtual';
import { ArrowDown, ArrowDownUp, ArrowUp } from 'lucide-react';
import { memo, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import { UiIcon } from '@/components/ui/UiIcon';
import { reconcileRows } from '@/lib/domain';
import { withDecNullsLast } from '@/lib/num';

declare module '@tanstack/react-table' {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  interface ColumnMeta<TData extends RowData, TValue> {
    /** Right-aligned tabular numeric column. */
    numeric?: boolean;
  }
}

export const VIRTUALIZE_ABOVE = 40;
export const VIRTUAL_OVERSCAN = 8;

export interface DataTableProps<T> {
  readonly data: readonly T[];
  /** Must be a module-level constant so column identity never changes between renders. */
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  readonly columns: readonly ColumnDef<T, any>[];
  /** Business key (e.g. `${account_id}:${cid}`, strategy_id, audit_id); never the array index. */
  readonly getRowId: (row: T) => string;
  readonly label: string;
  /** LIVE↔STALE only flips this attribute; the <table> is never unmounted. */
  readonly stale?: boolean;
  readonly rowHeight?: number;
  readonly virtualizeAbove?: number;
  /** Newest-first stream: keep the reading position when rows arrive above it and show "↑ 新增 N 条". */
  readonly reverseStream?: boolean;
  readonly initialSorting?: SortingState;
  readonly emptyText?: ReactNode;
}

interface RowProps<T> {
  readonly row: Row<T>;
  readonly index: number;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  readonly columns: readonly ColumnDef<T, any>[];
}

function DataRowImpl<T>({ row, index }: RowProps<T>) {
  return (
    <tr data-row-id={row.id} aria-rowindex={index + 2}>
      {row.getVisibleCells().map((cell) => (
        <td key={cell.id} className={cell.column.columnDef.meta?.numeric ? 'is-num' : undefined}>
          {flexRender(cell.column.columnDef.cell, cell.getContext())}
        </td>
      ))}
    </tr>
  );
}

// TanStack rebuilds Row objects whenever data changes; rows whose reconciled `original` is unchanged skip rendering.
const DataRow = memo(
  DataRowImpl,
  (a, b) => a.row.original === b.row.original && a.row.id === b.row.id && a.index === b.index && a.columns === b.columns,
) as typeof DataRowImpl;

function useReconciled<T>(data: readonly T[], getRowId: (row: T) => string): readonly T[] {
  const [memo, setMemo] = useState(() => ({ src: data, rows: data }));
  if (memo.src === data) return memo.rows;
  const rows = reconcileRows(memo.rows, data, getRowId);
  setMemo({ src: data, rows });
  return rows;
}

export function DataTable<T>({
  data,
  columns,
  getRowId,
  label,
  stale = false,
  rowHeight = 32,
  virtualizeAbove = VIRTUALIZE_ABOVE,
  reverseStream = false,
  initialSorting,
  emptyText,
}: DataTableProps<T>) {
  const rows = useReconciled(data, getRowId);
  const [sorting, setSorting] = useState<SortingState>(initialSorting ?? []);
  // Decimal columns keep null/invalid values at the bottom in both sort directions.
  const sortColumns = useMemo(() => withDecNullsLast(columns, sorting), [columns, sorting]);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const firstIdRef = useRef<string | null>(null);
  const [newAbove, setNewAbove] = useState(0);

  // eslint-disable-next-line react-hooks/incompatible-library
  const table = useReactTable<T>({
    data: rows as T[],
    columns: sortColumns as ColumnDef<T, unknown>[],
    getRowId: (row) => getRowId(row),
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    autoResetPageIndex: false,
    autoResetExpanded: false,
    autoResetAll: false,
  });

  const modelRows = table.getRowModel().rows;
  const virtual = modelRows.length > virtualizeAbove;
  const scrollable = virtual || reverseStream;
  const colCount = table.getVisibleLeafColumns().length;

  const virtualizer = useVirtualizer({
    count: virtual ? modelRows.length : 0,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => rowHeight,
    overscan: VIRTUAL_OVERSCAN,
    initialRect: { width: 0, height: rowHeight * 16 },
    getItemKey: (i) => modelRows[i]?.id ?? i,
  });

  // Anchor lock for newest-first streams: rows inserted above an operator who scrolled away keep his position.
  useLayoutEffect(() => {
    if (!reverseStream) return;
    const first = modelRows[0]?.id ?? null;
    const prevFirst = firstIdRef.current;
    firstIdRef.current = first;
    const el = scrollRef.current;
    if (!el || prevFirst === null || first === prevFirst) return;
    const inserted = modelRows.findIndex((r) => r.id === prevFirst);
    if (inserted <= 0 || el.scrollTop <= 0) return;
    el.scrollTop += inserted * rowHeight;
    setNewAbove((n) => n + inserted);
  }, [modelRows, reverseStream, rowHeight]);

  const jumpTop = () => {
    const el = scrollRef.current;
    if (el) el.scrollTop = 0;
    setNewAbove(0);
  };

  const items = virtual ? virtualizer.getVirtualItems() : [];
  const total = virtual ? virtualizer.getTotalSize() : 0;
  const padTop = items[0]?.start ?? 0;
  const padBottom = items.length > 0 ? total - (items[items.length - 1]?.end ?? 0) : 0;

  return (
    <div className="qp-dt" data-state={stale ? 'stale' : 'live'} data-virtual={virtual ? 'true' : undefined}>
      {newAbove > 0 ? (
        <button type="button" className="qp-dt-new" onClick={jumpTop}>
          ↑ 新增 {newAbove} 条
        </button>
      ) : null}
      <div
        ref={scrollRef}
        tabIndex={0}
        className="qp-table-wrap qp-dt-scroll"
        data-scroll={scrollable ? 'y' : undefined}
        onScroll={(e) => {
          if (newAbove > 0 && e.currentTarget.scrollTop <= 0) setNewAbove(0);
        }}
      >
        <table className="qp-table" aria-label={label} aria-rowcount={modelRows.length + 1}>
          <thead>
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id} aria-rowindex={1}>
                {hg.headers.map((header) => {
                  const col = header.column;
                  const sorted = col.getIsSorted();
                  const numeric = col.columnDef.meta?.numeric === true;
                  const content = header.isPlaceholder ? null : flexRender(col.columnDef.header, header.getContext());
                  return (
                    <th
                      key={header.id}
                      scope="col"
                      className={numeric ? 'is-num' : undefined}
                      aria-sort={
                        col.getCanSort() ? (sorted === 'asc' ? 'ascending' : sorted === 'desc' ? 'descending' : 'none') : undefined
                      }
                    >
                      {col.getCanSort() ? (
                        <button type="button" className="qp-dt-sort" onClick={col.getToggleSortingHandler()}>
                          <span>{content}</span>
                          <UiIcon icon={sorted === 'asc' ? ArrowUp : sorted === 'desc' ? ArrowDown : ArrowDownUp} size={14} />
                        </button>
                      ) : (
                        content
                      )}
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody>
            {virtual ? (
              <>
                {padTop > 0 ? (
                  <tr className="qp-dt-pad" aria-hidden="true">
                    <td colSpan={colCount} style={{ height: padTop }} />
                  </tr>
                ) : null}
                {items.map((vi) => {
                  const row = modelRows[vi.index];
                  return row ? <DataRow key={row.id} row={row} index={vi.index} columns={columns} /> : null;
                })}
                {padBottom > 0 ? (
                  <tr className="qp-dt-pad" aria-hidden="true">
                    <td colSpan={colCount} style={{ height: padBottom }} />
                  </tr>
                ) : null}
              </>
            ) : (
              modelRows.map((row, i) => <DataRow key={row.id} row={row} index={i} columns={columns} />)
            )}
            {modelRows.length === 0 && emptyText ? (
              <tr>
                <td colSpan={colCount} className="qp-dt-empty">
                  {emptyText}
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </div>
  );
}
