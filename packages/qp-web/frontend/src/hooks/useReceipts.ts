import { useSyncExternalStore } from 'react';

import type { FetchLike } from '@/lib/api';
import {
  checkAuditReceipt,
  RECEIPT_POLL_DELAYS_MS,
  RECEIPTS_KEY,
  ReceiptLedger,
  type InstanceTriplet,
  type ReceiptInterpretation,
  type ReceiptRecord,
} from '@/lib/writes';

const POLL_MS = 1000;
type TimerId = ReturnType<typeof setTimeout>;

export const AUTO_RECEIPT_ATTEMPTS = RECEIPT_POLL_DELAYS_MS.length;

export interface ReceiptFeedOptions {
  readonly fetchImpl?: FetchLike | undefined;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => TimerId) | undefined;
  readonly clearTimeoutImpl?: ((id: TimerId) => void) | undefined;
  /** Run the automatic 1s/3s/10s audit-receipt probes for UNKNOWN receipts while subscribed (default true). */
  readonly autoRecover?: boolean | undefined;
  /**
   * Turn PENDING receipts found at construction into UNKNOWN: sessionStorage is per tab, so a PENDING that
   * predates this page load lost its in-flight POST to a reload (the write may or may not have taken effect).
   */
  readonly adoptOrphanedPending?: boolean | undefined;
}

/** A receipt is resolved once the outcome is known; unresolved UNKNOWN/PENDING are never dismissable. */
export function receiptResolved(r: ReceiptRecord): boolean {
  if (r.state === 'PENDING') return false;
  if (r.state === 'UNKNOWN') return r.audit_outcome === 'PRIOR_BOOT';
  return true;
}

/** Automatic probes still to run for this receipt (0 → manual "查回执" only). */
export function autoProbesLeft(r: ReceiptRecord): number {
  if (r.state !== 'UNKNOWN' || r.audit_done === true || !r.route || !r.body) return 0;
  return Math.max(0, AUTO_RECEIPT_ATTEMPTS - (r.audit_attempts ?? 0));
}

/**
 * Observable view of the sessionStorage receipt ledger plus the UNKNOWN recovery loop (§4.7):
 * automatic `POST /api/actions/audit-receipt` at 1s / 3s / 10s, then manual checks only.
 * Same-tab writers call `refresh()`; other tabs are picked up via `storage` events and a 1s poll.
 */
export class ReceiptFeed {
  readonly ledger: ReceiptLedger;
  private snap: readonly ReceiptRecord[];
  private sig: string;
  private readonly listeners = new Set<() => void>();
  private timer: ReturnType<typeof setInterval> | null = null;
  private readonly probeTimers = new Map<string, TimerId>();
  private readonly checking = new Set<string>();
  private readonly fetchImpl: FetchLike | undefined;
  private readonly setTimer: (fn: () => void, ms: number) => TimerId;
  private readonly clearTimer: (id: TimerId) => void;
  private readonly autoRecover: boolean;

  constructor(ledger: ReceiptLedger = new ReceiptLedger(), opts: ReceiptFeedOptions = {}) {
    this.ledger = ledger;
    this.fetchImpl = opts.fetchImpl;
    this.setTimer = opts.setTimeoutImpl ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = opts.clearTimeoutImpl ?? ((id) => clearTimeout(id));
    this.autoRecover = opts.autoRecover ?? true;
    if (opts.adoptOrphanedPending === true) {
      for (const r of ledger.list()) {
        if (r.state === 'PENDING') {
          ledger.update(r.request_key, { state: 'UNKNOWN', note: '页面在等待执行响应时被刷新：结果未知，请查回执' });
        }
      }
    }
    this.snap = ledger.list();
    this.sig = this.signature(this.snap);
  }

  private signature(items: readonly ReceiptRecord[]): string {
    return items
      .map(
        (r) =>
          `${r.request_key}:${r.state}:${r.code ?? ''}:${r.note ?? ''}:${r.audit_outcome ?? ''}:` +
          `${r.audit_attempts ?? 0}:${r.audit_done === true ? 1 : 0}:${this.checking.has(r.request_key) ? 1 : 0}`,
      )
      .join('|');
  }

  refresh = (): void => {
    const next = this.ledger.list();
    const sig = this.signature(next);
    if (sig !== this.sig) {
      this.sig = sig;
      this.snap = next;
      for (const fn of this.listeners) fn();
    }
    this.pump();
  };

  private readonly onStorage = (evt: StorageEvent): void => {
    if (evt.key === null || evt.key === RECEIPTS_KEY) this.refresh();
  };

  subscribe = (cb: () => void): (() => void) => {
    this.listeners.add(cb);
    if (this.listeners.size === 1) {
      this.timer = setInterval(this.refresh, POLL_MS);
      globalThis.addEventListener?.('storage', this.onStorage);
      this.pump();
    }
    return () => {
      this.listeners.delete(cb);
      if (this.listeners.size === 0) {
        if (this.timer !== null) clearInterval(this.timer);
        this.timer = null;
        globalThis.removeEventListener?.('storage', this.onStorage);
        this.cancelProbes();
      }
    };
  };

  getSnapshot = (): readonly ReceiptRecord[] => this.snap;

  isChecking(requestKey: string): boolean {
    return this.checking.has(requestKey);
  }

  /** One audit-receipt probe against the original route + body. `auto` counts against the 1s/3s/10s budget. */
  async check(receipt: ReceiptRecord, auto = false): Promise<ReceiptInterpretation | null> {
    if (this.checking.has(receipt.request_key)) return null;
    this.checking.add(receipt.request_key);
    this.refresh();
    let interp: ReceiptInterpretation;
    try {
      interp = await checkAuditReceipt(receipt, this.ledger, this.fetchImpl ?? fetch);
    } finally {
      this.checking.delete(receipt.request_key);
    }
    if (auto) {
      const attempts = (receipt.audit_attempts ?? 0) + 1;
      this.ledger.update(receipt.request_key, {
        audit_attempts: attempts,
        audit_done: interp.done || attempts >= AUTO_RECEIPT_ATTEMPTS,
      });
    } else if (interp.done) {
      this.ledger.update(receipt.request_key, { audit_done: true });
    }
    this.refresh();
    return interp;
  }

  /** Remove a resolved (or VOID) receipt from the dock. Unresolved UNKNOWN/PENDING are never removed. */
  dismiss(requestKey: string): boolean {
    const r = this.ledger.list().find((x) => x.request_key === requestKey);
    if (!r || !receiptResolved(r)) return false;
    this.ledger.remove(requestKey);
    this.refresh();
    return true;
  }

  /** Void PENDING/UNKNOWN receipts minted under another (web_instance, build_id, boot_seq). */
  voidMismatched(inst: InstanceTriplet): void {
    const before = this.ledger.list();
    const stale = before.some(
      (r) =>
        (r.state === 'UNKNOWN' || r.state === 'PENDING') &&
        (r.web_instance !== inst.web_instance || r.build_id !== inst.build_id || r.boot_seq !== inst.boot_seq),
    );
    if (!stale) return;
    this.ledger.voidMismatched(inst);
    this.refresh();
  }

  /** Drop settled receipts (never unresolved UNKNOWN or PENDING, which must stay until resolved). */
  clearSettled(): void {
    this.ledger.save(this.ledger.list().filter((r) => !receiptResolved(r)));
    this.refresh();
  }

  private cancelProbes(): void {
    for (const id of this.probeTimers.values()) this.clearTimer(id);
    this.probeTimers.clear();
  }

  private pump(): void {
    if (!this.autoRecover || this.listeners.size === 0) return;
    const live = new Set<string>();
    for (const r of this.snap) {
      if (autoProbesLeft(r) === 0) continue;
      live.add(r.request_key);
      if (this.probeTimers.has(r.request_key) || this.checking.has(r.request_key)) continue;
      const delay = RECEIPT_POLL_DELAYS_MS[r.audit_attempts ?? 0] ?? RECEIPT_POLL_DELAYS_MS.at(-1) ?? 10_000;
      const key = r.request_key;
      this.probeTimers.set(
        key,
        this.setTimer(() => {
          this.probeTimers.delete(key);
          const cur = this.ledger.list().find((x) => x.request_key === key);
          if (!cur || autoProbesLeft(cur) === 0) return;
          void this.check(cur, true);
        }, delay),
      );
    }
    for (const [key, id] of this.probeTimers) {
      if (!live.has(key)) {
        this.clearTimer(id);
        this.probeTimers.delete(key);
      }
    }
  }
}

export const receiptFeed = new ReceiptFeed(undefined, { adoptOrphanedPending: true });

export function useReceipts(feed: ReceiptFeed = receiptFeed): readonly ReceiptRecord[] {
  return useSyncExternalStore(feed.subscribe, feed.getSnapshot);
}
