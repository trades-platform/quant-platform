// The six key display states. Each differs by glyph, text and border style as
// well as colour (styles/components.css .qp-st[data-st=...]), so they remain
// distinguishable in greyscale and for colour-blind operators.
export const STATUS_KINDS = Object.freeze({
  OK: Object.freeze({ glyph: '\u25cf', label: 'OK', hint: '正常', border: 'solid' }),
  STALE: Object.freeze({ glyph: '\u25cc', label: 'STALE', hint: '过期（最近已知）', border: 'dashed' }),
  DISABLED: Object.freeze({ glyph: '\u25cb', label: 'DISABLED', hint: '未启用', border: 'solid-muted' }),
  UNOBSERVED: Object.freeze({ glyph: '?', label: 'UNOBSERVED', hint: '未观测', border: 'dotted' }),
  MANUAL_HOLD: Object.freeze({ glyph: '\u25a3', label: 'MANUAL_HOLD', hint: '锁门（需主机 CLI 关闭）', border: 'solid-hold' }),
  UNKNOWN: Object.freeze({ glyph: '!', label: 'UNKNOWN', hint: '委托状态未知（账户新单门已关）', border: 'solid-unknown' }),
});

// Placeholders: distinct from null (em dash), 0/false/[], STALE and UNOBSERVED.
export const PLACEHOLDER_KINDS = Object.freeze({
  NOT_WIRED: '未接入（M1）',
  NOT_LOADED: '未加载',
  NOT_NEGOTIATED: '此 qp-exec 未声明该能力',
  TRUNCATED: '部分（已截断）',
});

/** Map a qp-exec `obs.state` to a badge kind. Anything unrecognised is never shown as OK. */
export function obsKind(state) {
  return state === 'OK' || state === 'STALE' || state === 'DISABLED' || state === 'UNOBSERVED' ? state : 'UNOBSERVED';
}

export const EXEC_LINK_STATE_LABELS = Object.freeze({
  connecting: '连接中',
  live: '实时',
  unresponsive: '实时·无响应',
  lost: '失联',
  stopped_clean: '已停机（清洁）',
  not_running: '未运行',
});

export function envKind(env) {
  if (typeof env !== 'string') return 'other';
  if (/^(prod|production|live|real)/i.test(env)) return 'prod';
  if (/^(sim|paper|dev|test)/i.test(env)) return 'sim';
  return 'other';
}
