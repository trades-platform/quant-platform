import { useCallback, useState } from 'react';

/**
 * Largest Int64: `before=<max>` asks for the newest page as a cursor page, i.e. a point-in-time snapshot
 * (cursor keys are read-through only and never subscribed).
 */
export const HEAD_CURSOR = '9223372036854775807';

export interface CursorPages {
  /** Cursor of the page shown, or null for the head. */
  readonly before: string | null;
  readonly depth: number;
  readonly older: (nextBefore: string) => void;
  readonly newer: () => void;
  readonly reset: () => void;
}

/** Stack of `before` cursors for older/newer navigation; no page totals are invented. */
export function useCursorPages(): CursorPages {
  const [stack, setStack] = useState<readonly string[]>([]);
  const older = useCallback((next: string) => setStack((s) => [...s, next]), []);
  const newer = useCallback(() => setStack((s) => s.slice(0, -1)), []);
  const reset = useCallback(() => setStack([]), []);
  return { before: stack.at(-1) ?? null, depth: stack.length, older, newer, reset };
}
