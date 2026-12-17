// HTTP error classification per WEB-V2-SKELETON-FINAL §4.3.

import { parseRetryAfterMs } from '@/lib/time';
import type { ApiEnvelope } from '@/types/wire';

export const MAX_VIEW_PENDING_RETRIES = 3;

export type ApiErrorKind =
  | 'FATAL_HOST'
  | 'CLIENT_BUG'
  | 'VIEW_PENDING'
  | 'EXEC_UNAVAILABLE'
  | 'CAPABILITY'
  | 'START_CONFLICT'
  | 'UNCONFIGURED'
  | 'OTHER';

export interface ClassifiedApiError {
  readonly kind: ApiErrorKind;
  readonly status: number;
  readonly code: string | null;
  readonly retryableRead: boolean;
  readonly retryAfterMs: number | null;
  readonly fatalStop: boolean;
  readonly capability: string | null;
  readonly reason: string | null;
  readonly message: string;
}

function readCode(env: ApiEnvelope | null): string | null {
  if (env === null || typeof env !== 'object') return null;
  return 'code' in env && typeof env.code === 'string' ? env.code : null;
}

function readStrField(env: ApiEnvelope | null, key: 'capability' | 'reason'): string | null {
  if (env === null || typeof env !== 'object') return null;
  if (key in env) {
    const val = (env as Readonly<Record<string, unknown>>)[key];
    return typeof val === 'string' ? val : null;
  }
  return null;
}

export function classifyApiError(
  status: number,
  env: ApiEnvelope | null,
  retryAfterHeader: string | null = null,
): ClassifiedApiError {
  const code = readCode(env);
  const capability = readStrField(env, 'capability');
  const reason = readStrField(env, 'reason');

  if (status === 421 || code === 'E_BAD_HOST') {
    return {
      kind: 'FATAL_HOST',
      status,
      code: code ?? 'E_BAD_HOST',
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: true,
      capability: null,
      reason: null,
      message: '请通过本机回环地址 http://127.0.0.1:<port>/ 访问控制台。',
    };
  }

  if (
    status === 403 ||
    status === 405 ||
    status === 415 ||
    (status === 400 && code === 'E_BAD_KEY') ||
    code === 'E_BAD_ORIGIN' ||
    code === 'E_MISSING_HEADER' ||
    code === 'E_CONTENT_TYPE'
  ) {
    return {
      kind: 'CLIENT_BUG',
      status,
      code,
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: false,
      capability: null,
      reason,
      message: `前端请求被守卫拒绝（${status} ${code ?? 'UNKNOWN'}）`,
    };
  }

  if (status === 503 && code === 'E_VIEW_PENDING') {
    return {
      kind: 'VIEW_PENDING',
      status,
      code,
      retryableRead: true,
      retryAfterMs: parseRetryAfterMs(retryAfterHeader, 1000),
      fatalStop: false,
      capability: null,
      reason: null,
      message: '视图快照准备中，稍后重试读取。',
    };
  }

  if (code === 'E_CAPABILITY' || (status === 501 && capability !== null)) {
    return {
      kind: 'CAPABILITY',
      status,
      code: code ?? 'E_CAPABILITY',
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: false,
      capability,
      reason: null,
      message: capability
        ? `此 qp-exec 未声明能力 ${capability}，请改用主机 CLI。`
        : '此 qp-exec 未声明所需能力，请改用主机 CLI。',
    };
  }

  if (status === 503 && code === 'E_EXEC_UNAVAILABLE') {
    return {
      kind: 'EXEC_UNAVAILABLE',
      status,
      code,
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: false,
      capability: null,
      reason: null,
      message: 'qp-exec 不可达。',
    };
  }

  if (status === 409 && (code === 'E_STALE_BOOT' || code === 'E_START_BLOCKED')) {
    return {
      kind: 'START_CONFLICT',
      status,
      code,
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: false,
      capability: null,
      reason,
      message:
        code === 'E_STALE_BOOT'
          ? '平台启动序号已变化，请刷新后重新确认。'
          : `平台启动被阻止（${reason ?? 'UNKNOWN'}）。`,
    };
  }

  if (status === 501 && (code === 'E_LAUNCH_UNCONFIGURED' || code === 'E_DEPLOY_UNCONFIGURED')) {
    return {
      kind: 'UNCONFIGURED',
      status,
      code,
      retryableRead: false,
      retryAfterMs: null,
      fatalStop: false,
      capability: null,
      reason: null,
      message:
        code === 'E_LAUNCH_UNCONFIGURED'
          ? '本机 qp-web 未配置平台启动命令。'
          : '本机 qp-web 未配置策略部署工具。',
    };
  }

  return {
    kind: 'OTHER',
    status,
    code,
    retryableRead: false,
    retryAfterMs: null,
    fatalStop: false,
    capability,
    reason,
    message: `请求失败（${status}${code ? ` ${code}` : ''}）`,
  };
}
