// The single "is this page really live" projection used by the top bar and every view (no green without proof).
export const LIVE_MAX_AGE_MS = 5_000;

/**
 * live == BFF says live && the stream is accepted and not dead && qp-exec freshness is known and <= 5 s &&
 * the page's subscription set was accepted. Anything else returns a reason and every view renders STALE.
 */
export function liveness({ meta, transport, streamDead, execAgeMs, subsAccepted }) {
  if (transport === 'console_down') return { live: false, reason: 'CONSOLE_DOWN' };
  if (transport === 'capacity') return { live: false, reason: 'CAPACITY' };
  if (meta === null) return { live: false, reason: 'CONNECTING' };
  if (transport !== 'stream') return { live: false, reason: 'NO_STREAM' };
  if (streamDead) return { live: false, reason: 'STREAM_DEAD' };
  if (meta.exec.state !== 'live') return { live: false, reason: `EXEC_${meta.exec.state.toUpperCase()}` };
  if (execAgeMs === null) return { live: false, reason: 'FRESHNESS_UNKNOWN' };
  if (execAgeMs > LIVE_MAX_AGE_MS) return { live: false, reason: 'EXEC_STALE' };
  if (!subsAccepted) return { live: false, reason: 'SUBS_PENDING' };
  return { live: true, reason: null };
}

export const LIVENESS_TEXT = Object.freeze({
  CONSOLE_DOWN: '控制台已断开',
  CAPACITY: '未接入实时（窗口已满）',
  CONNECTING: '连接中',
  NO_STREAM: '未接入实时',
  STREAM_DEAD: '事件流中断',
  EXEC_CONNECTING: '连接中',
  EXEC_UNRESPONSIVE: '实时·无响应',
  EXEC_LOST: '失联',
  EXEC_STOPPED_CLEAN: '已停机（清洁）',
  EXEC_NOT_RUNNING: '未运行',
  FRESHNESS_UNKNOWN: '新鲜度未知',
  EXEC_STALE: '数据过期',
  SUBS_PENDING: '订阅登记中',
});

/**
 * Data readiness the stream-level projection above cannot see: a GLOBAL write (pause / shutdown) is only allowed
 * when the views that show its blast radius are each LIVE (loaded, not failed, not stale). `views` maps a view name
 * to a ViewStore.view() result ({state: NOT_LOADED | ERROR | STALE | LIVE}).
 */
export const SAFETY_VIEWS = Object.freeze(['runtime_info', 'risk_and_queues', 'operations']);
export const SAFETY_VIEW_TEXT = Object.freeze({ runtime_info: '运行信息', risk_and_queues: '风控与暂停', operations: '长动作' });
const VIEW_STATE_TEXT = Object.freeze({ NOT_LOADED: '未就绪', ERROR: '读取失败', STALE: '已过期' });

/** null when every safety view is LIVE, otherwise {view, state} for the first one that is not. */
export function safetyViewsNotReady(views) {
  for (const view of SAFETY_VIEWS) {
    const state = views?.[view]?.state ?? 'NOT_LOADED';
    if (state !== 'LIVE') return { view, state: VIEW_STATE_TEXT[state] ? state : 'NOT_LOADED' };
  }
  return null;
}

export function safetyViewsBlock(views) {
  const bad = safetyViewsNotReady(views);
  return bad === null ? null : `${SAFETY_VIEW_TEXT[bad.view]}视图${VIEW_STATE_TEXT[bad.state]}：禁止盲写全局范围（等待视图恢复或用主机 CLI）`;
}

/** Lifecycle for gating writes comes from runtime_info only (never the connection's welcome frame); null = unknown. */
export function gatingLifecycle(ri) {
  return ri?.data?.lifecycle?.state ?? null;
}
