import { html } from '../lib/preact.js';
import { Placeholder, StatusBadge } from '../ui/status.js';
import { obsKind } from '../lib/status-kinds.js';
import { gatingLifecycle, safetyViewsBlock } from '../lib/liveness.js';

export function Page({ title, children }) {
  return html`<section><h1>${title}</h1>${children}</section>`;
}

/**
 * Why a write button is disabled (null = allowed). Mirrors the server gates so the operator sees the reason
 * before clicking; qp-exec still decides. The lifecycle comes from runtime_info only: without it (never loaded / failed)
 * every write is refused, and writes that need current data also refuse a stale runtime_info. `views`
 * ({runtime_info, risk_and_queues, operations}) additionally requires every safety view to be LIVE (GLOBAL writes).
 */
export function writeBlock(snap, ri, { caps = ['scoped_writes'], allowStale = false, allowDraining = false, views = null } = {}) {
  if (snap.writesLocked) return '控制台已升级或重启：请刷新页面';
  const conn = snap.meta?.exec?.connected;
  if (!conn) return 'qp-exec 未连接：请用主机 CLI';
  for (const cap of caps) if (!snap.capabilities.has(cap)) return `此 qp-exec 未声明 ${cap}：请用主机 CLI`;
  if (views !== null) {
    const why = safetyViewsBlock(views);
    if (why !== null) return why;
  }
  const life = gatingLifecycle(ri);
  if (life === null) return '运行信息未就绪：生命周期未知，拒绝写入';
  if (life === 'STOPPING' || life === 'STOPPED_CLEAN') return '停机中：拒绝全部写入';
  if (life === 'DRAINING' && !allowDraining) return '排空中：只允许中止停机与冻结';
  if (!snap.live) {
    if (!allowStale) return '视图过期：只允许当前明确范围的暂停与冻结';
    if (snap.transport !== 'stream' || snap.meta?.exec?.state !== 'live') return 'qp-exec 不可达：请用主机 CLI';
  }
  if (!allowStale && ri.state !== 'LIVE') return '运行信息已过期：等待刷新后再写入';
  return null;
}

export const PAUSE_SCOPE_RE = /^(GLOBAL|ACCOUNT:[a-z0-9_]{1,32}|STRATEGY:[A-Za-z][A-Za-z0-9_.-]{0,63}|BOOK:[A-Za-z][A-Za-z0-9_.-]{0,63}:[a-z0-9_]{1,16})$/;

/**
 * New-pause gate. An explicit narrow scope may still be paused from a stale page; a GLOBAL pause is never blind:
 * it needs runtime_info, risk_and_queues and operations all LIVE (advisory D1-01).
 */
export function pauseBlock(snap, views, scope, { cancel = false } = {}) {
  if (!PAUSE_SCOPE_RE.test(scope)) return '范围无效（GLOBAL / ACCOUNT:a / STRATEGY:s / BOOK:s:b）';
  const caps = cancel ? ['scoped_writes', 'pause_cancel_open'] : ['scoped_writes'];
  return writeBlock(snap, views.runtime_info, { caps, allowStale: true, views: scope === 'GLOBAL' ? views : null });
}

export function ActionButton({ label, block, onClick, danger = false, testid }) {
  return html`<span class="qp-action">
    <button type="button" class=${danger ? 'qp-btn-open-door' : 'secondary'} disabled=${block !== null} onClick=${onClick} data-testid=${testid}>${label}</button>
    ${block !== null ? html`<small class="qp-why">${block}</small>` : null}
  </span>`;
}

export function ObsBadge({ obs }) {
  if (!obs) return html`<${Placeholder} kind="NOT_WIRED" />`;
  return html`<${StatusBadge} kind=${obsKind(obs.state)} />`;
}

const PROC_KIND = Object.freeze({ LIVE: 'OK', CRASHED: 'MANUAL_HOLD', ABSENT: 'DISABLED', EXITED: 'DISABLED' });
export function ProcBadge({ state, host }) {
  const text = host ? `${state}·${host}` : state;
  return html`<${StatusBadge} kind=${PROC_KIND[state] ?? 'STALE'} text=${text} />`;
}

export function GateBadge({ open }) {
  return open ? html`<span class="qp-gate" data-gate="open">○ OPEN</span>` : html`<span class="qp-gate" data-gate="closed">⊘ CLOSED</span>`;
}

export function NotWired({ what }) {
  return html`<p><${Placeholder} kind="NOT_WIRED" /> ${what}</p>`;
}

export function isOpenBarrier(b) {
  return b.state !== 'VERIFIED';
}
