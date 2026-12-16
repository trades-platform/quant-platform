// MANUAL resume confirmation rules (ARCH-FINAL §3.4): when a preview stops being confirmable, and the checks a
// fresh cache-bypassing re-read must pass before resume-manual is sent. Pure; all integers are decimal strings.
import { cmpDec, isDecStr } from './decimal.js';

/** Earliest abs_deadline_us among the targets of may_trade paths, or null. */
export function previewDeadline(view) {
  let best = null;
  for (const p of view?.paths ?? []) {
    if (!p.may_trade) continue;
    const s = (view.strategies ?? []).find((x) => x.strategy_id === p.strategy_id);
    const d = s?.target && s.target.book === p.book ? s.target.abs_deadline_us : null;
    if (isDecStr(d) && (best === null || cmpDec(d, best) < 0)) best = d;
  }
  return best;
}

/** Reason the preview has expired at qp-web time `webNowUs` (decimal string or null), or null. */
export function previewExpired(view, webNowUs) {
  const d = previewDeadline(view);
  if (d === null) return null;
  if (!isDecStr(webNowUs)) return 'qp-web 时钟未知：无法判断目标是否到期';
  return cmpDec(webNowUs, d) >= 0 ? '预览中可下单路径的目标已到期：请重新审阅' : null;
}

const SAME_INSTANCE = ['web_instance', 'cache_epoch', 'boot_seq'];

/**
 * Checks on the fresh re-read (`POST /api/actions/resume-preview` answer) before resume-manual may be sent.
 * `shown` is the view meta + data the dialog displayed; `pause` the row the operator opened; `instance` the current
 * SSE hello; `ctx` the write context about to be sent. Returns null or a reason.
 */
export function confirmCheck({ status, body, shown, pause, webNowUs, instance, ctx }) {
  if (status !== 200 || body === null || typeof body !== 'object') return '取证失败：未取得新鲜预览';
  const { meta, view } = body;
  if (!meta || !view || !shown?.meta || !shown?.data) return '取证失败：应答不完整';
  if (meta.stale !== false) return '预览已过期';
  for (const k of SAME_INSTANCE) {
    if (meta[k] !== shown.meta[k] || instance?.[k] !== shown.meta[k]) return '平台或控制台实例已变化：请重新审阅';
  }
  if (ctx?.boot_seq !== shown.meta.boot_seq) return '平台实例已变化：请重新审阅';
  if (body.digest_ok !== true || view.evidence_digest !== shown.data.evidence_digest) return '预览已变化：请重新审阅';
  if (view.complete !== true) return '预览不完整：只能经 CLI 解除';
  const p = view.pause;
  if (p.kind !== 'MANUAL' || p.pause_id !== pause.pause_id || p.scope_key !== pause.scope_key || p.pause_ver !== pause.pause_ver) {
    return '暂停已变化：请重新审阅';
  }
  return previewExpired(view, webNowUs);
}
