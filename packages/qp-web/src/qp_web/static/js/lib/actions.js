// Write pipeline helpers: request keys, the receipt ledger in sessionStorage, and outcome classification.

export const RECEIPTS_KEY = 'qp.web.receipts';
const TYPED_REJECTIONS = new Set([
  'E_CONFLICT', 'E_BUSY', 'E_SCOPE', 'E_NOT_FOUND', 'E_STALE_CONTEXT', 'E_STOPPING', 'E_INVALID_PARAMS',
  'E_UNSUPPORTED', 'E_RATE', 'E_BACKPRESSURE',
]);

export function newRequestKey(rand = () => globalThis.crypto.randomUUID()) {
  return `web.${rand()}`;
}

/**
 * EXECUTED: origin exec + status OK. REJECTED: never forwarded, or a typed qp-exec rejection. UNKNOWN: everything else
 * (no answer, 502 E_DELIVERY_UNKNOWN, E_INTERNAL, unparseable 5xx) — the write may have taken effect.
 */
export function classify(httpStatus, body) {
  if (body && body.origin === 'exec' && body.status === 'OK' && httpStatus === 200) return 'EXECUTED';
  if (body && body.origin === 'web' && body.forwarded === false) return 'REJECTED';
  if (body && body.origin === 'exec' && body.status === 'ERR' && TYPED_REJECTIONS.has(body.code)) return 'REJECTED';
  return 'UNKNOWN';
}

export const ERROR_TEXT = Object.freeze({
  E_STALE_CONTEXT: '平台实例已变化（重启或切换），此确认已作废，未做任何修改。',
  E_CONFLICT: '对象已被修改（版本不符），未做任何修改。',
  E_BUSY: '该策略已有进行中的长动作。',
  E_STOPPING: '平台停机中，拒绝写入。',
  E_RATE: 'qp-exec 繁忙，本次未执行；不会自动重试。',
  E_BACKPRESSURE: 'qp-exec 繁忙，本次未执行；不会自动重试。',
  E_INVALID_PARAMS: '参数无效。',
  E_SCOPE: '范围不符。',
  E_NOT_FOUND: '对象不存在。',
  E_UNSUPPORTED: 'qp-exec 不支持此操作。',
  E_CAPABILITY: '此 qp-exec 未声明所需能力，请改用主机 CLI。',
  E_EXEC_UNAVAILABLE: 'qp-exec 不可达，未发送。',
  E_DELIVERY_UNKNOWN: '请求可能已送达、可能已生效：结果未知。不要用同一操作重发，请查询回执。',
  E_INTERNAL: 'qp-exec 内部错误：结果未知，请查询回执。',
});

export function errorText(code) {
  return ERROR_TEXT[code] ?? `错误 ${code ?? '未知'}`;
}

/** Persistent receipt ledger (sessionStorage). A receipt is voided when web_instance/build_id/boot_seq change. */
export class ReceiptLedger {
  constructor(storage = globalThis.sessionStorage) {
    this.storage = storage;
  }

  list() {
    try {
      const raw = this.storage?.getItem(RECEIPTS_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr : [];
    } catch {
      return [];
    }
  }

  save(items) {
    try {
      this.storage?.setItem(RECEIPTS_KEY, JSON.stringify(items.slice(-50)));
    } catch {
      // storage full or disabled: receipts last for this page only
    }
  }

  add(receipt) {
    const items = this.list().filter((r) => r.request_key !== receipt.request_key);
    items.push(receipt);
    this.save(items);
    return receipt;
  }

  update(requestKey, patch) {
    const items = this.list().map((r) => (r.request_key === requestKey ? { ...r, ...patch } : r));
    this.save(items);
    return items.find((r) => r.request_key === requestKey) ?? null;
  }

  voidMismatched({ web_instance, build_id, boot_seq }) {
    const items = this.list().map((r) =>
      r.state === 'UNKNOWN' || r.state === 'PENDING'
        ? (r.web_instance !== web_instance || r.build_id !== build_id || r.boot_seq !== boot_seq
            ? { ...r, state: 'VOID' }
            : r)
        : r);
    this.save(items);
    return items;
  }

  /** An unresolved UNKNOWN receipt for the same (action, scope) blocks re-opening that action (except pause/freeze). */
  blocking(action, scopeKey) {
    if (action === 'pause' || action === 'freeze') return null;
    return this.list().find((r) => r.state === 'UNKNOWN' && r.action === action && r.scope_key === scopeKey) ?? null;
  }
}

/**
 * What a receipt read means (§4.2). Only a 200 answer is evidence about the write; 501/503/409/other failures are
 * "could not read", never "not committed". `retry` says whether a later attempt may help.
 */
export function receiptOutcome(status, body) {
  if (status === 200) {
    const o = body?.outcome;
    if (o === 'COMMITTED') return { state: 'EXECUTED', note: '回执确认：已提交（首次结果）', done: true };
    if (o === 'KEY_REUSED') return { state: 'CONFLICT', note: '该请求键已用于另一请求', done: true };
    if (o === 'PRIOR_BOOT') return { state: 'UNKNOWN', note: '记录属于上一轮启动，仅展示', done: true };
    if (o === 'NOT_FOUND') return { state: 'UNKNOWN', note: null, done: false, notFound: true };
    return { state: 'UNKNOWN', note: '回执应答无法识别：结果仍未知', done: true };
  }
  const code = body?.code ?? null;
  if (status === 501 || code === 'E_CAPABILITY') {
    return { state: 'UNKNOWN', note: '此 qp-exec 不支持回执查询：结果仍未知，请用主机 CLI 查询（qp admin operation）', done: true };
  }
  if (status === 503 || status === 0) {
    return { state: 'UNKNOWN', note: `回执查询失败（${code ?? 'qp-web 不可达'}）：qp-exec 或控制台不可达，结果仍未知`, done: false };
  }
  const what = code === null ? String(status) : `${status} ${code}`;
  return { state: 'UNKNOWN', note: `回执查询失败（${what}）：结果仍未知`, done: status === 400 };
}
