import { html, useEffect, useState } from '../lib/preact.js';
import { ReceiptLedger, classify, errorText, newRequestKey } from '../lib/actions.js';
import { postJson } from '../lib/http.js';
import { StatusBadge } from './status.js';
import { useSnapshot } from './context.js';

export const ledger = new ReceiptLedger();
const listeners = new Set();
const notify = () => { for (const fn of listeners) fn(ledger.list()); };

/** Instance context as seen on this page (runtime_info if live, else the BFF-reported connected identity). */
export function pageCtx(snap, runtimeInfo) {
  const ri = runtimeInfo?.state === 'LIVE' ? runtimeInfo.data : null;
  const c = snap.meta?.l2?.connected;
  if (ri) return { env: ri.env, execution_group: ri.execution_group, db_id: ri.db_id, boot_seq: ri.boot_seq };
  if (c) return { env: c.env, execution_group: c.execution_group, db_id: c.db_id, boot_seq: c.boot_seq };
  return null;
}

const RECOVERY_DELAYS_MS = [1_000, 3_000, 10_000];

async function recover(receipt, attempt = 0) {
  const r = await postJson('/api/actions/audit-receipt', { route: receipt.route, ...receipt.body });
  const outcome = r.body?.outcome;
  if (outcome === 'COMMITTED') ledger.update(receipt.request_key, { state: 'EXECUTED', note: '回执确认：已提交（首次结果）', result: r.body.receipt });
  else if (outcome === 'KEY_REUSED') ledger.update(receipt.request_key, { state: 'CONFLICT', note: '该请求键已用于另一请求' });
  else if (outcome === 'PRIOR_BOOT') ledger.update(receipt.request_key, { state: 'UNKNOWN', note: '记录属于上一轮启动，仅展示' });
  else if (attempt + 1 < RECOVERY_DELAYS_MS.length) setTimeout(() => recover(receipt, attempt + 1), RECOVERY_DELAYS_MS[attempt + 1]);
  else ledger.update(receipt.request_key, { note: `截至 ${new Date().toLocaleTimeString()} 未见已提交记录（不等于未执行）` });
  notify();
}

/** Send one confirmed write. Exactly one request_key per confirmation; never retried automatically. */
export async function submitWrite(snap, ctx, route, scopeKey, params, label) {
  const pending = ledger.blocking(route, scopeKey);
  if (pending !== null) {
    ledger.update(pending.request_key, { note: '同一范围的同类请求结果未知：请先再查回执或放弃该收据，再重新发起。' });
    notify();
    return { cls: 'BLOCKED', body: null, status: 0 };
  }
  const body = { ctx, request_key: newRequestKey(), scope_key: scopeKey, params };
  const rec = ledger.add({
    request_key: body.request_key, route, action: route, scope_key: scopeKey, label, body, state: 'PENDING',
    web_instance: snap.instance?.web_instance ?? null, build_id: snap.instance?.build_id ?? null,
    boot_seq: ctx?.boot_seq ?? null, created_ms: Date.now(),
  });
  notify();
  const r = await postJson(`/api/actions/${route}`, body);
  const cls = classify(r.status, r.body);
  const patch = {
    state: cls, code: r.body?.code ?? null, detail: r.body?.detail ?? null, result: r.body?.result ?? null,
    note: cls === 'EXECUTED' ? null : errorText(r.status === 0 ? 'E_DELIVERY_UNKNOWN' : r.body?.code),
  };
  ledger.update(rec.request_key, patch);
  notify();
  if (cls === 'UNKNOWN' && snap.capabilities.has('audit_receipt')) setTimeout(() => recover(rec), RECOVERY_DELAYS_MS[0]);
  return { cls, body: r.body, status: r.status };
}

const RECEIPT_KIND = Object.freeze({
  PENDING: ['STALE', '发送中'], EXECUTED: ['OK', '已执行'], REJECTED: ['DISABLED', '未执行（已拒绝）'],
  UNKNOWN: ['UNKNOWN', '结果未知'], CONFLICT: ['UNKNOWN', '请求键冲突'], VOID: ['DISABLED', '已作废'],
});

/** Persistent action receipts (errors and unknown outcomes stay until dismissed, unlike toasts). */
export function ReceiptList() {
  const snap = useSnapshot();
  const [items, setItems] = useState(() => ledger.list());
  useEffect(() => { listeners.add(setItems); return () => listeners.delete(setItems); }, []);
  const inst = snap.instance;
  useEffect(() => {
    if (inst === null || inst.boot_seq === null) return;
    ledger.voidMismatched(inst);
    notify();
  }, [inst?.web_instance, inst?.build_id, inst?.boot_seq]);
  const shown = items.slice(-6).reverse();
  if (shown.length === 0) return null;
  return html`<section class="qp-receipts" aria-label="操作回执">
    ${shown.map((r) => {
      const [kind, text] = RECEIPT_KIND[r.state] ?? ['UNOBSERVED', r.state];
      return html`<div class="qp-receipt" data-state=${r.state} data-request-key=${r.request_key}>
        <${StatusBadge} kind=${kind} text=${text} />
        <strong>${r.label}</strong> <code>${r.request_key.slice(0, 16)}…</code>
        ${r.code ? html` <code>${r.code}</code>` : null}
        ${(r.result?.operation_id ?? r.detail?.operation_id) ? html` · 长动作 <code>${r.result?.operation_id ?? r.detail.operation_id}</code>` : null}
        ${r.note ? html`<div><small>${r.note}</small></div>` : null}
        ${r.state === 'UNKNOWN' ? html`<button type="button" class="secondary outline" onClick=${() => recover(r, RECOVERY_DELAYS_MS.length - 1)}>再查回执</button>` : null}
        ${['EXECUTED', 'REJECTED', 'VOID', 'CONFLICT'].includes(r.state) || r.state === 'UNKNOWN'
          ? html`<button type="button" class="secondary outline" onClick=${() => {
              ledger.save(ledger.list().filter((x) => x.request_key !== r.request_key)); notify();
            }}>${r.state === 'UNKNOWN' ? '放弃该收据' : '关闭'}</button>` : null}
      </div>`;
    })}
  </section>`;
}
