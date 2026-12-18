// Three-tier write interlock gate (§4.6 single source of truth).
// - L0 global preconditions apply to ALL tiers (NO subscription requirement in L0).
// - Lifecycle comes ONLY from runtime_info.lifecycle.state (NEVER welcome / meta.exec.connected.lifecycle_state).
// - DRAINING allows ONLY freeze (Tier C) and shutdown-abort (Tier B); forbids pause and all other writes.
// - Tier C (narrow pause / freeze) works even when STALE, SUBS_PENDING, or subs-clipped.

import {
  gatingLifecycle,
  SAFETY_VIEW_TEXT,
  SAFETY_VIEWS,
  type LinkSnap,
  type ViewSlot,
} from '@/lib/realtime';
import type { RuntimeInfoData } from '@/types/wire';
import type { ReceiptRecord } from './receipts';

export type WriteTier = 'A' | 'B' | 'C';

export type GatedAction =
  | 'pause'
  | 'freeze'
  | 'withdraw'
  | 'shutdown'
  | 'shutdown-abort'
  | 'data-restart'
  | 'data-maint'
  | 'resume-manual'
  | 'strat-deploy'
  | 'strat-switch'
  | 'strat-start'
  | 'strat-stop'
  | 'strat-restart'
  | 'serial-restore';

export interface WriteGateInput {
  readonly action: GatedAction;
  readonly scopeKey: string;
  readonly link: LinkSnap;
  /** The runtime_info view slot (ONLY authoritative source of lifecycle.state). */
  readonly runtimeInfo: ViewSlot<RuntimeInfoData> | null | undefined;
  /** Additional view slots that must be live & accepted for Tier A/B actions (and safety views for GLOBAL writes). */
  readonly views?: Readonly<Record<string, ViewSlot | undefined>> | undefined;
  /** Extra view keys required to be ready/live for this specific action. */
  readonly requiredViews?: readonly string[] | undefined;
  /** Set true when pause requests cancel_open (requires pause_cancel_open capability). */
  readonly cancelOpen?: boolean | undefined;
  /** Blocking UNKNOWN receipt for (action, scopeKey), if any. */
  readonly blockingReceipt?: ReceiptRecord | null | undefined;
}

export interface WriteGateResult {
  readonly enabled: boolean;
  readonly tier: WriteTier;
  readonly reason: string | null;
  readonly lifecycleNote: string | null;
  readonly missingCapability: string | null;
}

const TIER_A_ACTIONS = new Set<GatedAction>(['resume-manual', 'strat-switch', 'strat-start', 'serial-restore']);

export function classifyWriteTier(action: GatedAction, scopeKey: string): WriteTier {
  if (action === 'freeze') return 'C';
  if (action === 'pause') return scopeKey === 'GLOBAL' ? 'B' : 'C';
  if (TIER_A_ACTIONS.has(action)) return 'A';
  return 'B';
}

export function requiredCapabilities(action: GatedAction, cancelOpen = false): readonly string[] {
  const caps: string[] = ['scoped_writes'];
  if (action === 'resume-manual') caps.push('resume_preview');
  if (action === 'strat-switch') caps.push('switch_cas');
  if (action === 'data-maint') caps.push('data_maint');
  if (action === 'pause' && cancelOpen) caps.push('pause_cancel_open');
  return caps;
}

function isNarrowScope(scopeKey: string): boolean {
  return (
    scopeKey.startsWith('ACCOUNT:') ||
    scopeKey.startsWith('STRATEGY:') ||
    scopeKey.startsWith('BOOK:') ||
    scopeKey.startsWith('SYMBOL:')
  );
}

function deny(
  tier: WriteTier,
  reason: string,
  missingCapability: string | null = null,
): WriteGateResult {
  return Object.freeze({
    enabled: false,
    tier,
    reason,
    lifecycleNote: null,
    missingCapability,
  });
}

function viewSlotLabel(key: string): string {
  const name = key.split('?')[0] ?? key;
  if (name in SAFETY_VIEW_TEXT) {
    return SAFETY_VIEW_TEXT[name as keyof typeof SAFETY_VIEW_TEXT];
  }
  return name;
}

function checkViewLive(key: string, slot: ViewSlot | undefined): string | null {
  if (!slot || slot.meta === null) {
    return `${viewSlotLabel(key)}视图${slot?.status === 'error' ? '读取失败' : '未就绪'}`;
  }
  if (slot.subscription === 'clipped') {
    return `${viewSlotLabel(key)}视图未订阅（超出上限）`;
  }
  if (slot.subscription === 'pending') {
    return `${viewSlotLabel(key)}视图订阅同步中`;
  }
  if (slot.stale || slot.status !== 'ready') {
    return `${viewSlotLabel(key)}视图已过期`;
  }
  return null;
}

/**
 * Evaluate whether a write action is enabled under §4.6 three-tier write interlock.
 */
export function evaluateWriteGate(input: WriteGateInput): WriteGateResult {
  const { action, scopeKey, link, runtimeInfo, views, requiredViews, cancelOpen = false, blockingReceipt } = input;
  const tier = classifyWriteTier(action, scopeKey);

  // ---------------- L0: Global preconditions (apply to ALL tiers, no subscription requirement)
  if (link.writesLocked) {
    return deny(tier, '控制台已升级或实例已变更，请刷新页面后再操作');
  }
  if (link.transport !== 'stream') {
    const label =
      link.transport === 'capacity'
        ? '已有 4 个控制台窗口在线，当前窗口禁止写入'
        : link.transport === 'connecting'
          ? '正在建立实时事件流'
          : '控制台事件流已断开，禁止写入';
    return deny(tier, label);
  }
  if (link.meta === null || link.meta.exec.state !== 'live') {
    return deny(tier, 'qp-exec 非实时状态，禁止写入');
  }
  const connected = link.meta.exec.connected;
  if (connected === null || link.hello === null || connected.boot_seq !== link.hello.boot_seq) {
    return deny(tier, '执行实例上下文未对齐（boot_seq 不一致或缺失），禁止写入');
  }

  // ---------------- Capabilities
  for (const cap of requiredCapabilities(action, cancelOpen)) {
    if (!link.capabilities.has(cap)) {
      return deny(tier, `此 qp-exec 未声明能力 ${cap}，请改用主机 CLI`, cap);
    }
  }

  // ---------------- Unresolved (PENDING / UNKNOWN) receipt: never blocks a Tier C narrow stop
  if (tier !== 'C' && blockingReceipt) {
    const what = blockingReceipt.state === 'PENDING' ? '发送中的' : '未决 UNKNOWN ';
    return deny(tier, `存在${what}回执（${blockingReceipt.request_key}），禁止重复发送，请先查询回执`);
  }

  // ---------------- Narrow scope sanity for Tier C
  if (tier === 'C' && !isNarrowScope(scopeKey)) {
    return deny(tier, '窄范围止损写操作必须指定明确对象范围');
  }

  // ---------------- Lifecycle gating (ONLY from runtime_info.lifecycle.state, NEVER welcome)
  const riHasData = runtimeInfo !== null && runtimeInfo !== undefined && runtimeInfo.meta !== null;
  const lifecycle = riHasData ? gatingLifecycle(runtimeInfo) : null;
  const lifecycleNote =
    riHasData && (runtimeInfo.stale || runtimeInfo.status !== 'ready') ? '生命周期为最近已知' : null;

  if (lifecycle === null) {
    if (tier !== 'C') {
      return deny(tier, '运行信息视图未就绪，生命周期未知：禁止执行 A/B 级写操作');
    }
    // Tier C proceeds under server arbitration when runtime_info is absent/errored
    return Object.freeze({
      enabled: true,
      tier,
      reason: null,
      lifecycleNote: '生命周期未知（由服务端最终裁决）',
      missingCapability: null,
    });
  }

  if (lifecycle === 'STOPPING' || lifecycle === 'STOPPED_CLEAN') {
    return deny(tier, `平台处于 ${lifecycle} 状态，禁止写入`);
  }

  if (lifecycle === 'DRAINING') {
    if (action !== 'freeze' && action !== 'shutdown-abort') {
      return deny(
        tier,
        action === 'pause'
          ? '平台停机排空（DRAINING）中，禁止新建暂停（允许 freeze 或中止停机）'
          : '平台停机排空（DRAINING）中，仅允许 freeze 与中止停机',
      );
    }
  } else if (action === 'shutdown-abort') {
    // RUNNING (not DRAINING)
    return deny(tier, '仅平台处于停机排空（DRAINING）阶段时才可中止停机');
  }

  // ---------------- Tier C passes without requiring subsAccepted or live views!
  if (tier === 'C') {
    return Object.freeze({
      enabled: true,
      tier,
      reason: null,
      lifecycleNote,
      missingCapability: null,
    });
  }

  // ---------------- Tier A & Tier B: require accepted subscriptions & live views
  if (!link.subsAccepted) {
    return deny(tier, '订阅尚未被服务端接受（SUBS_PENDING），禁止执行 A/B 级写操作');
  }
  if (!link.live) {
    return deny(tier, '连接非实时或新鲜度已过期，禁止执行 A/B 级写操作');
  }

  // Global blast-radius actions require all 3 SAFETY_VIEWS live
  const isGlobalSafetyAction =
    (action === 'pause' && scopeKey === 'GLOBAL') ||
    action === 'shutdown' ||
    action === 'shutdown-abort';

  const neededKeys = new Set<string>(requiredViews ?? []);
  if (isGlobalSafetyAction) {
    for (const k of SAFETY_VIEWS) neededKeys.add(k);
  }

  for (const key of neededKeys) {
    const slot = key === 'runtime_info' ? (views?.[key] ?? runtimeInfo ?? undefined) : views?.[key];
    const problem = checkViewLive(key, slot);
    if (problem !== null) {
      return deny(tier, `${problem}：禁止盲写（等待视图恢复或改用主机 CLI）`);
    }
  }

  return Object.freeze({
    enabled: true,
    tier,
    reason: null,
    lifecycleNote: null,
    missingCapability: null,
  });
}
