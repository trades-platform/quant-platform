import { createContext, useContext, type ReactNode } from 'react';

const FracCtx = createContext<Readonly<Record<string, number>>>({});

/**
 * Per-column fraction widths (see columnFracDigits) so every Num in a column shows the same number of decimals
 * and the decimal points line up. Row cells read it through context, so memoised rows still update.
 */
export function ColumnFracProvider({ value, children }: { value: Readonly<Record<string, number>>; children: ReactNode }) {
  return <FracCtx.Provider value={value}>{children}</FracCtx.Provider>;
}

export function useColumnFrac(column: string): number | undefined {
  return useContext(FracCtx)[column];
}
