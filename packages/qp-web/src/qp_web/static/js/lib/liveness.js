// The single "is this page really live" projection used by the top bar and every view (no green without proof).
export const LIVE_MAX_AGE_MS = 5_000;

/**
 * live == BFF says live && the stream is accepted and not dead && L2 freshness is known and <= 5 s &&
 * the page's subscription set was accepted. Anything else returns a reason and every view renders STALE.
 */
export function liveness({ meta, transport, streamDead, l2AgeMs, subsAccepted }) {
  if (transport === 'console_down') return { live: false, reason: 'CONSOLE_DOWN' };
  if (transport === 'capacity') return { live: false, reason: 'CAPACITY' };
  if (meta === null) return { live: false, reason: 'CONNECTING' };
  if (transport !== 'stream') return { live: false, reason: 'NO_STREAM' };
  if (streamDead) return { live: false, reason: 'STREAM_DEAD' };
  if (meta.l2.state !== 'live') return { live: false, reason: `L2_${meta.l2.state.toUpperCase()}` };
  if (l2AgeMs === null) return { live: false, reason: 'FRESHNESS_UNKNOWN' };
  if (l2AgeMs > LIVE_MAX_AGE_MS) return { live: false, reason: 'L2_STALE' };
  if (!subsAccepted) return { live: false, reason: 'SUBS_PENDING' };
  return { live: true, reason: null };
}

export const LIVENESS_TEXT = Object.freeze({
  CONSOLE_DOWN: '控制台已断开',
  CAPACITY: '未接入实时（窗口已满）',
  CONNECTING: '连接中',
  NO_STREAM: '未接入实时',
  STREAM_DEAD: '事件流中断',
  L2_CONNECTING: '连接中',
  L2_UNRESPONSIVE: '实时·无响应',
  L2_LOST: '失联',
  L2_STOPPED_CLEAN: '已停机（清洁）',
  L2_NOT_RUNNING: '未运行',
  FRESHNESS_UNKNOWN: '新鲜度未知',
  L2_STALE: '数据过期',
  SUBS_PENDING: '订阅登记中',
});
