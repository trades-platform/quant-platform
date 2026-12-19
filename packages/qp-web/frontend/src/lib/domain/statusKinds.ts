// Display state vocabulary: each differs by glyph, text, border style, and color
// so states remain distinguishable in greyscale and for color-blind operators.

import type { ExecLinkState, ObsState } from '@/types/wire';

export type StatusKindKey = 'OK' | 'STALE' | 'DISABLED' | 'UNOBSERVED' | 'MANUAL_HOLD' | 'UNKNOWN';

export interface StatusKindDef {
  readonly glyph: string;
  readonly label: StatusKindKey;
  readonly hint: string;
  readonly border: string;
}

export const STATUS_KINDS: Readonly<Record<StatusKindKey, StatusKindDef>> = Object.freeze({
  OK: Object.freeze({ glyph: '\u25cf', label: 'OK', hint: '正常', border: 'solid' }),
  STALE: Object.freeze({ glyph: '\u25cc', label: 'STALE', hint: '过期（最近已知）', border: 'dashed' }),
  DISABLED: Object.freeze({ glyph: '\u25cb', label: 'DISABLED', hint: '未启用', border: 'solid-muted' }),
  UNOBSERVED: Object.freeze({ glyph: '?', label: 'UNOBSERVED', hint: '未观测', border: 'dotted' }),
  MANUAL_HOLD: Object.freeze({
    glyph: '\u25a3',
    label: 'MANUAL_HOLD',
    hint: '锁门（需主机 CLI 关闭）',
    border: 'solid-hold',
  }),
  UNKNOWN: Object.freeze({
    glyph: '!',
    label: 'UNKNOWN',
    hint: '委托状态未知（账户新单门已关）',
    border: 'solid-unknown',
  }),
});

export const PLACEHOLDER_KINDS = Object.freeze({
  NOT_WIRED: '未接入（M1）',
  NOT_LOADED: '未加载',
  NOT_NEGOTIATED: '此 qp-exec 未声明该能力',
  TRUNCATED: '部分（已截断）',
});

/** Map a qp-exec `obs.state` to a badge kind. Anything unrecognised is never shown as OK. */
export function obsKind(state: unknown): ObsState {
  return state === 'OK' || state === 'STALE' || state === 'DISABLED' || state === 'UNOBSERVED'
    ? state
    : 'UNOBSERVED';
}

export const EXEC_LINK_STATE_LABELS: Readonly<Record<ExecLinkState, string>> = Object.freeze({
  connecting: '连接中',
  live: '实时',
  unresponsive: '实时·无响应',
  lost: '失联',
  stopped_clean: '已停机（清洁）',
  not_running: '未运行',
});

export type EnvKind = 'prod' | 'sim' | 'other';

export function envKind(env: unknown): EnvKind {
  if (typeof env !== 'string') return 'other';
  if (/^(prod|production|live|real)/i.test(env)) return 'prod';
  if (/^(sim|paper|dev|test)/i.test(env)) return 'sim';
  return 'other';
}

/** Plain-Chinese display text for status codes shown in pills and dots; unrecognised codes are shown as they are. */
const STATUS_TEXT: Readonly<Record<string, string>> = Object.freeze({
  OK: '正常',
  WARN: '警告',
  DANGER: '异常',
  UNKNOWN: '未知',
  MANUAL_HOLD: '人工锁门',
  STALE: '数据过期',
  DISABLED: '未启用',
  UNOBSERVED: '未观测',
  LIVE: '运行中',
  STARTING: '启动中',
  EXITED: '已退出',
  ABSENT: '未运行',
  CRASHED: '已崩溃',
  BOOTING: '启动中',
  RECOVERING: '恢复中',
  READY: '就绪',
  RECONCILING: '对账中',
  DEGRADED: '降级',
  OFFLINE: '离线',
  DOWN: '中断',
  DISCONNECTED: '已断开',
  DRAINING: '排空中',
  STOPPING: '停止中',
  OPEN: '开放',
  CLOSED: '关闭',
  ACTIVE: '生效中',
  SUCCEEDED: '成功',
  FAILED: '失败',
  CANCELLED: '已取消',
  ABANDONED: '已放弃',
  RUNNING: '运行中',
  PENDING: '等待中',
  TIMED_OUT: '超时',
  INTERRUPTED: '已中断',
});

export function statusText(code: string | null | undefined): string {
  if (code === null || code === undefined || code === '') return '—';
  return STATUS_TEXT[code] ?? code;
}

/** A market-data source's role: SIGNAL feeds strategy signals only; REFERENCE prices qp-exec orders. */
export function sourceRoleText(role: string): string {
  return role === 'SIGNAL' ? '信号源' : role === 'REFERENCE' ? '定价源' : role;
}

const SOURCE_STATUS_TEXT: Readonly<Record<string, string>> = Object.freeze({
  OK: '正常',
  STALE: '暂无新行情',
  GAP: '行情缺口',
  DOWN: '中断',
});

export function sourceStatusText(status: string): string {
  return SOURCE_STATUS_TEXT[status] ?? statusText(status);
}

const PAUSE_KIND_TEXT: Readonly<Record<string, string>> = Object.freeze({
  MANUAL: '人工',
  SHUTDOWN: '停机',
  EMERGENCY: '紧急',
});

export function pauseKindText(kind: string): string {
  return PAUSE_KIND_TEXT[kind] ?? kind;
}

const STALE_REASON_TEXT: Readonly<Record<string, string>> = Object.freeze({
  LAGGING: '推送滞后',
  EXEC_LINK: '执行根失联',
  SUBS_PENDING: '订阅待确认',
  SUBS_CLIPPED: '超出订阅上限',
});

/** Why a view is stale; error codes (E_*) and unknown reasons are shown as they are. */
export function staleReasonText(reason: string): string {
  return STALE_REASON_TEXT[reason] ?? statusText(reason);
}
