// Single "is this page really live" projection used by the top bar and every view (no green without proof).

import type { ExecLifecycleState, MetaDoc, RuntimeInfoData } from '@/types/wire';
import type { RawTransportState } from './watchdog';

export const LIVE_MAX_AGE_MS = 5_000;

export interface LivenessInput {
  readonly meta: MetaDoc | null;
  readonly transport: RawTransportState | 'dead';
  readonly streamDead: boolean;
  readonly execAgeMs: number | null;
  readonly subsAccepted: boolean;
}

export interface LivenessResult {
  readonly live: boolean;
  readonly reason: string | null;
}

/**
 * live == BFF says live && stream is accepted and not dead && qp-exec freshness is known and <= 5 s
 * && the page's subscription set was accepted. Anything else returns a reason and views render STALE.
 */
export function liveness({
  meta,
  transport,
  streamDead,
  execAgeMs,
  subsAccepted,
}: LivenessInput): LivenessResult {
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

export const LIVENESS_TEXT: Readonly<Record<string, string>> = Object.freeze({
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

export type LegacyViewState = 'NOT_LOADED' | 'ERROR' | 'STALE' | 'LIVE';

export interface ViewReadiness {
  readonly state: LegacyViewState;
}

export const SAFETY_VIEWS = Object.freeze(['runtime_info', 'risk_and_queues', 'operations'] as const);
export type SafetyViewName = (typeof SAFETY_VIEWS)[number];

export const SAFETY_VIEW_TEXT: Readonly<Record<SafetyViewName, string>> = Object.freeze({
  runtime_info: '运行信息',
  risk_and_queues: '风控与暂停',
  operations: '长动作',
});

const VIEW_STATE_TEXT: Readonly<Record<Exclude<LegacyViewState, 'LIVE'>, string>> = Object.freeze({
  NOT_LOADED: '未就绪',
  ERROR: '读取失败',
  STALE: '已过期',
});

export function safetyViewsNotReady(
  views: Readonly<Record<string, ViewReadiness | undefined>> | null | undefined,
): { readonly view: SafetyViewName; readonly state: Exclude<LegacyViewState, 'LIVE'> } | null {
  for (const view of SAFETY_VIEWS) {
    const raw = views?.[view]?.state ?? 'NOT_LOADED';
    if (raw !== 'LIVE') {
      const normalized: Exclude<LegacyViewState, 'LIVE'> =
        raw === 'ERROR' || raw === 'STALE' ? raw : 'NOT_LOADED';
      return { view, state: normalized };
    }
  }
  return null;
}

export function safetyViewsBlock(
  views: Readonly<Record<string, ViewReadiness | undefined>> | null | undefined,
): string | null {
  const bad = safetyViewsNotReady(views);
  return bad === null
    ? null
    : `${SAFETY_VIEW_TEXT[bad.view]}视图${VIEW_STATE_TEXT[bad.state]}：禁止盲写全局范围（等待视图恢复或用主机 CLI）`;
}

/**
 * Lifecycle for gating writes comes ONLY from runtime_info (never welcome / meta.exec.connected).
 * Returns null when unknown.
 */
export function gatingLifecycle(
  ri: { readonly data?: Pick<RuntimeInfoData, 'lifecycle'> | undefined } | null | undefined,
): ExecLifecycleState | null {
  return ri?.data?.lifecycle?.state ?? null;
}
