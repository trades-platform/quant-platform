import { html } from '../lib/preact.js';
import { Placeholder, StatusBadge } from '../ui/status.js';
import { obsKind } from '../lib/status-kinds.js';

export function Page({ title, children }) {
  return html`<section><h1>${title}</h1>${children}</section>`;
}

/**
 * Why a write button is disabled (null = allowed). Mirrors the server gates so the operator sees the reason
 * before clicking; L2 still decides.
 */
export function writeBlock(snap, ri, { caps = ['scoped_writes'], allowStale = false, allowDraining = false } = {}) {
  if (snap.writesLocked) return '控制台已升级或重启：请刷新页面';
  const conn = snap.meta?.l2?.connected;
  if (!conn) return 'L2 未连接：请用主机 CLI';
  for (const cap of caps) if (!snap.capabilities.has(cap)) return `此 L2 未声明 ${cap}：请用主机 CLI`;
  const life = ri?.data?.lifecycle?.state ?? conn.lifecycle_state;
  if (life === 'STOPPING' || life === 'STOPPED_CLEAN') return '停机中：拒绝全部写入';
  if (life === 'DRAINING' && !allowDraining) return '排空中：只允许中止停机与冻结';
  if (!snap.live) {
    if (!allowStale) return '视图过期：只允许当前明确范围的暂停与冻结';
    if (snap.transport !== 'stream' || snap.meta?.l2?.state !== 'live') return 'L2 不可达：请用主机 CLI';
  }
  return null;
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
