import { useSyncExternalStore } from 'react';

import { RECEIPTS_KEY, ReceiptLedger, type ReceiptRecord } from '@/lib/writes';

const POLL_MS = 1000;

function signature(items: readonly ReceiptRecord[]): string {
  return items.map((r) => `${r.request_key}:${r.state}:${r.code ?? ''}`).join('|');
}

/**
 * Observable view of the sessionStorage receipt ledger. Same-tab writers call `refresh()`;
 * other tabs are picked up via `storage` events, and a 1s poll covers writers that do neither.
 */
export class ReceiptFeed {
  readonly ledger: ReceiptLedger;
  private snap: readonly ReceiptRecord[];
  private sig: string;
  private readonly listeners = new Set<() => void>();
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(ledger: ReceiptLedger = new ReceiptLedger()) {
    this.ledger = ledger;
    this.snap = ledger.list();
    this.sig = signature(this.snap);
  }

  refresh = (): void => {
    const next = this.ledger.list();
    const sig = signature(next);
    if (sig === this.sig) return;
    this.sig = sig;
    this.snap = next;
    for (const fn of this.listeners) fn();
  };

  private readonly onStorage = (evt: StorageEvent): void => {
    if (evt.key === null || evt.key === RECEIPTS_KEY) this.refresh();
  };

  subscribe = (cb: () => void): (() => void) => {
    this.listeners.add(cb);
    if (this.listeners.size === 1) {
      this.timer = setInterval(this.refresh, POLL_MS);
      globalThis.addEventListener?.('storage', this.onStorage);
    }
    return () => {
      this.listeners.delete(cb);
      if (this.listeners.size === 0) {
        if (this.timer !== null) clearInterval(this.timer);
        this.timer = null;
        globalThis.removeEventListener?.('storage', this.onStorage);
      }
    };
  };

  getSnapshot = (): readonly ReceiptRecord[] => this.snap;

  /** Drop settled receipts (never UNKNOWN or PENDING, which must stay until resolved). */
  clearSettled(): void {
    this.ledger.save(this.ledger.list().filter((r) => r.state === 'UNKNOWN' || r.state === 'PENDING'));
    this.refresh();
  }
}

export const receiptFeed = new ReceiptFeed();

export function useReceipts(feed: ReceiptFeed = receiptFeed): readonly ReceiptRecord[] {
  return useSyncExternalStore(feed.subscribe, feed.getSnapshot);
}
