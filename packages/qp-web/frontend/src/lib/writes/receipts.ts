// Persistent write receipt ledger in sessionStorage['qp.web.receipts'] (§4.7).
// Receipts with PENDING/UNKNOWN state are voided if (web_instance, build_id, boot_seq) change.

import { parseStoredJson, stringifyStoredJson } from '@/lib/json';
import type { VerStr } from '@/lib/num';
import type { WriteBody } from '@/types/wire';
import type { WriteRoutePath } from './requestKey';

export const RECEIPTS_KEY = 'qp.web.receipts';
export const RECEIPT_POLL_DELAYS_MS: readonly number[] = Object.freeze([1_000, 3_000, 10_000]);
const MAX_RECEIPTS = 50;

export type ReceiptState = 'PENDING' | 'EXECUTED' | 'REJECTED' | 'UNKNOWN' | 'CONFLICT' | 'VOID';

export interface ReceiptRecord {
  readonly request_key: string;
  readonly route?: WriteRoutePath | undefined;
  readonly action: string;
  readonly scope_key: string;
  readonly state: ReceiptState;
  readonly web_instance: string;
  readonly build_id: string;
  readonly boot_seq: VerStr | string | null;
  readonly body_sha256?: string | undefined;
  readonly body?: WriteBody | undefined;
  readonly code?: string | null | undefined;
  readonly note?: string | null | undefined;
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export interface InstanceTriplet {
  readonly web_instance: string;
  readonly build_id: string;
  readonly boot_seq: VerStr | string | null;
}

export class ReceiptLedger {
  private readonly storage: StorageLike | null;

  constructor(storage?: StorageLike | null) {
    if (storage !== undefined) {
      this.storage = storage;
    } else {
      try {
        this.storage = globalThis.sessionStorage ?? null;
      } catch {
        this.storage = null;
      }
    }
  }

  list(): ReceiptRecord[] {
    try {
      const raw = this.storage?.getItem(RECEIPTS_KEY);
      if (!raw) return [];
      const parsed = parseStoredJson(raw);
      return Array.isArray(parsed) ? (parsed as ReceiptRecord[]) : [];
    } catch {
      return [];
    }
  }

  save(items: readonly ReceiptRecord[]): void {
    try {
      this.storage?.setItem(RECEIPTS_KEY, stringifyStoredJson(items.slice(-MAX_RECEIPTS)));
    } catch {
      // Storage full or disabled: receipts remain in memory for the current flow only.
    }
  }

  add(receipt: ReceiptRecord): ReceiptRecord {
    const items = this.list().filter((r) => r.request_key !== receipt.request_key);
    items.push(receipt);
    this.save(items);
    return receipt;
  }

  update(requestKey: string, patch: Partial<ReceiptRecord>): ReceiptRecord | null {
    const items = this.list().map((r) => (r.request_key === requestKey ? { ...r, ...patch } : r));
    this.save(items);
    return items.find((r) => r.request_key === requestKey) ?? null;
  }

  voidMismatched(inst: InstanceTriplet): ReceiptRecord[] {
    const items: ReceiptRecord[] = this.list().map((r) => {
      if (r.state !== 'UNKNOWN' && r.state !== 'PENDING') return r;
      const mismatch =
        r.web_instance !== inst.web_instance ||
        r.build_id !== inst.build_id ||
        r.boot_seq !== inst.boot_seq;
      return mismatch ? { ...r, state: 'VOID' } : r;
    });
    this.save(items);
    return items;
  }

  /**
   * An unresolved UNKNOWN receipt for the same (action, scope_key) blocks re-opening that write,
   * except pause and freeze which are always allowed as protective stop-loss actions.
   */
  blocking(action: string, scopeKey: string): ReceiptRecord | null {
    if (action === 'pause' || action === 'freeze') return null;
    return this.list().find((r) => r.state === 'UNKNOWN' && r.action === action && r.scope_key === scopeKey) ?? null;
  }
}
