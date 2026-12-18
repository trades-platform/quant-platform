// Write outcome classification and audit-receipt interpretation (§4.7).

import type { ApiEnvelope, AuditReceiptOutcome, AuditReceiptResponse } from '@/types/wire';

export type WriteOutcome = 'EXECUTED' | 'REJECTED' | 'UNKNOWN';

const TYPED_REJECTIONS = new Set([
  'E_CONFLICT',
  'E_BUSY',
  'E_SCOPE',
  'E_NOT_FOUND',
  'E_STALE_CONTEXT',
  'E_STOPPING',
  'E_INVALID_PARAMS',
  'E_UNSUPPORTED',
  'E_RATE',
  'E_BACKPRESSURE',
]);

// GuardMiddleware refuses these before any routing ({origin: 'web', code}, no `forwarded` key): never sent to qp-exec.
const GUARD_REJECTIONS: ReadonlyMap<number, ReadonlySet<string>> = new Map([
  [403, new Set(['E_BAD_ORIGIN', 'E_MISSING_HEADER'])],
  [415, new Set(['E_CONTENT_TYPE'])],
  [421, new Set(['E_BAD_HOST'])],
]);

function isGuardRejection(httpStatus: number | null, body: Readonly<Record<string, unknown>>): boolean {
  if (httpStatus === null || body['origin'] !== 'web') return false;
  const code = body['code'];
  return typeof code === 'string' && (GUARD_REJECTIONS.get(httpStatus)?.has(code) ?? false);
}

/**
 * EXECUTED: origin exec + status OK + HTTP 200.
 * REJECTED: web forwarded === false, a GuardMiddleware refusal (403/415/421 with its code), or a typed qp-exec
 * rejection.
 * UNKNOWN: everything else (no answer, 502 E_DELIVERY_UNKNOWN, E_INTERNAL, unparseable 5xx) —
 * the write may have taken effect.
 */
export function classify(httpStatus: number | null, body: ApiEnvelope | Readonly<Record<string, unknown>> | null): WriteOutcome {
  if (body && body['origin'] === 'exec' && body['status'] === 'OK' && httpStatus === 200) {
    return 'EXECUTED';
  }
  if (body && body['origin'] === 'web' && body['forwarded'] === false) {
    return 'REJECTED';
  }
  if (body && isGuardRejection(httpStatus, body)) {
    return 'REJECTED';
  }
  if (
    body &&
    body['origin'] === 'exec' &&
    body['status'] === 'ERR' &&
    typeof body['code'] === 'string' &&
    TYPED_REJECTIONS.has(body['code'])
  ) {
    return 'REJECTED';
  }
  return 'UNKNOWN';
}

export const ERROR_TEXT: Readonly<Record<string, string>> = Object.freeze({
  E_STALE_CONTEXT: '平台实例已变化（重启或切换），此确认已作废，未做任何修改。',
  E_CONFLICT: '对象已被修改（版本不符），未做任何修改。',
  E_BUSY: '已有进行中的长动作（同一对象同一时刻只允许一个），未执行。',
  E_STOPPING: '平台停机中，拒绝写入。',
  E_RATE: '请求过于频繁（限频），本次未执行；不会自动重试。',
  E_BACKPRESSURE: 'qp-exec 繁忙，本次未执行；不会自动重试。',
  E_INVALID_PARAMS: '参数无效。',
  E_SCOPE: '范围不符。',
  E_NOT_FOUND: '对象不存在。',
  E_UNSUPPORTED: 'qp-exec 不支持此操作。',
  E_CAPABILITY: '此 qp-exec 未声明所需能力，请改用主机 CLI。',
  E_EXEC_UNAVAILABLE: 'qp-exec 不可达，未发送。',
  E_DELIVERY_UNKNOWN: '请求可能已送达、可能已生效：结果未知。不要用同一操作重发，请查询回执。',
  E_INTERNAL: 'qp-exec 内部错误：结果未知，请查询回执。',
  E_BAD_HOST: '请通过本机回环地址访问控制台；请求已被控制台拒绝，未发送。',
  E_BAD_ORIGIN: '请求来源不符，已被控制台拒绝，未发送。',
  E_MISSING_HEADER: '请求缺少必需的请求头，已被控制台拒绝，未发送。',
  E_CONTENT_TYPE: '请求内容类型不符，已被控制台拒绝，未发送。',
});

export function errorText(code: string | null | undefined): string {
  if (code && code in ERROR_TEXT) {
    return ERROR_TEXT[code] as string;
  }
  return `错误 ${code ?? '未知'}`;
}

export interface ReceiptInterpretation {
  readonly state: 'EXECUTED' | 'CONFLICT' | 'UNKNOWN';
  readonly note: string | null;
  readonly done: boolean;
  readonly notFound?: true;
  /** Raw audit-receipt outcome when the probe got an HTTP 200 answer. */
  readonly outcome?: AuditReceiptOutcome;
}

/**
 * Interpret an audit-receipt probe reply. Only HTTP 200 is evidence about the write;
 * 501/503/409/0 mean "could not read", never "not committed".
 */
export function receiptOutcome(
  status: number | null,
  body: AuditReceiptResponse | Readonly<Record<string, unknown>> | null,
): ReceiptInterpretation {
  if (status === 200) {
    const o = body?.['outcome'];
    if (o === 'COMMITTED') return { state: 'EXECUTED', note: '回执确认：已提交（首次结果）', done: true, outcome: o };
    if (o === 'KEY_REUSED') return { state: 'CONFLICT', note: '该请求键已用于另一请求', done: true, outcome: o };
    if (o === 'PRIOR_BOOT') return { state: 'UNKNOWN', note: '记录属于上一轮启动，仅展示', done: true, outcome: o };
    if (o === 'NOT_FOUND') return { state: 'UNKNOWN', note: null, done: false, notFound: true, outcome: o };
    return { state: 'UNKNOWN', note: '回执应答无法识别：结果仍未知', done: true };
  }
  const code = typeof body?.['code'] === 'string' ? body['code'] : null;
  if (status === 501 || code === 'E_CAPABILITY') {
    return {
      state: 'UNKNOWN',
      note: '此 qp-exec 不支持回执查询：结果仍未知，请用主机 CLI 查询（qp admin operation）',
      done: true,
    };
  }
  if (status === 503 || status === 0 || status === null) {
    return {
      state: 'UNKNOWN',
      note: `回执查询失败（${code ?? 'qp-web 不可达'}）：qp-exec 或控制台不可达，结果仍未知`,
      done: false,
    };
  }
  const what = code === null ? String(status) : `${status} ${code}`;
  return {
    state: 'UNKNOWN',
    note: `回执查询失败（${what}）：结果仍未知`,
    done: status === 400,
  };
}
