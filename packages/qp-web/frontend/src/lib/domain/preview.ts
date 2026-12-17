// MANUAL resume confirmation rules (ARCH-FINAL §3.4, WEB-V2-SKELETON-FINAL §4.7):
// double-lock preview verification before sending resume-manual.

import { cmpDec, isDecStr, type UsStr, type VerStr } from '@/lib/num';
import type { PreviewPause, ResumePreviewData, ViewMeta, WriteContext } from '@/types/wire';

export interface PreviewViewLike {
  readonly pause: PreviewPause;
  readonly complete: boolean;
  readonly evidence_digest: string;
  readonly paths: readonly Pick<ResumePreviewData['paths'][number], 'strategy_id' | 'book' | 'may_trade'>[];
  readonly strategies?: readonly {
    readonly strategy_id: string;
    readonly target: { readonly book: string; readonly abs_deadline_us: UsStr | null } | null;
  }[];
}

/** Earliest abs_deadline_us among targets of may_trade paths, or null. */
export function previewDeadline(view: PreviewViewLike | null | undefined): UsStr | null {
  let best: UsStr | null = null;
  for (const p of view?.paths ?? []) {
    if (!p.may_trade) continue;
    const s = (view?.strategies ?? []).find((x) => x.strategy_id === p.strategy_id);
    const d = s?.target && s.target.book === p.book ? s.target.abs_deadline_us : null;
    if (isDecStr(d) && (best === null || cmpDec(d, best) < 0)) {
      best = d as UsStr;
    }
  }
  return best;
}

/** Reason the preview has expired at qp-web time `webNowUs`, or null. */
export function previewExpired(
  view: PreviewViewLike | null | undefined,
  webNowUs: UsStr | string | null | undefined,
): string | null {
  const d = previewDeadline(view);
  if (d === null) return null;
  if (!isDecStr(webNowUs)) return 'qp-web 时钟未知：无法判断目标是否到期';
  return cmpDec(webNowUs, d) >= 0 ? '预览中可下单路径的目标已到期：请重新审阅' : null;
}

export interface ConfirmCheckInstance {
  readonly web_instance: string;
  readonly cache_epoch: VerStr | string;
  readonly boot_seq: VerStr | string | null;
}

export interface ConfirmCheckInput {
  readonly status: number | null;
  readonly body:
    | {
        readonly meta?: Pick<ViewMeta, 'web_instance' | 'cache_epoch' | 'boot_seq' | 'stale'> | null | undefined;
        readonly view?: PreviewViewLike | null | undefined;
        readonly digest_ok?: boolean | undefined;
        readonly match?: boolean | undefined;
      }
    | null
    | undefined;
  readonly shown:
    | {
        readonly meta?: Pick<ViewMeta, 'web_instance' | 'cache_epoch' | 'boot_seq' | 'stale'> | null | undefined;
        readonly data?: PreviewViewLike | null | undefined;
      }
    | null
    | undefined;
  readonly pause: PreviewPause;
  readonly webNowUs: UsStr | string | null | undefined;
  readonly instance: ConfirmCheckInstance | null | undefined;
  readonly ctx: Pick<WriteContext, 'boot_seq'> | null | undefined;
}

/**
 * Checks on the fresh cache-bypassing re-read (`POST /api/actions/resume-preview`)
 * before `resume-manual` may be sent. Returns null when valid, or a blocking reason.
 */
export function confirmCheck({
  status,
  body,
  shown,
  pause,
  webNowUs,
  instance,
  ctx,
}: ConfirmCheckInput): string | null {
  if (status !== 200 || body === null || body === undefined || typeof body !== 'object') {
    return '取证失败：未取得新鲜预览';
  }
  const { meta, view } = body;
  if (!meta || !view || !shown?.meta || !shown?.data) return '取证失败：应答不完整';
  if (meta.stale !== false) return '预览已过期';
  if (
    meta.web_instance !== shown.meta.web_instance ||
    instance?.web_instance !== shown.meta.web_instance ||
    meta.cache_epoch !== shown.meta.cache_epoch ||
    instance?.cache_epoch !== shown.meta.cache_epoch ||
    meta.boot_seq !== shown.meta.boot_seq ||
    instance?.boot_seq !== shown.meta.boot_seq
  ) {
    return '平台或控制台实例已变化：请重新审阅';
  }
  if (!ctx || shown.meta.boot_seq === null || ctx.boot_seq !== shown.meta.boot_seq) {
    return '平台实例已变化：请重新审阅';
  }
  if (
    body.digest_ok !== true ||
    body.match === false ||
    view.evidence_digest !== shown.data.evidence_digest
  ) {
    return '预览已变化：请重新审阅';
  }
  if (view.complete !== true) return '预览不完整：只能经 CLI 解除';
  const p = view.pause;
  if (
    p.kind !== 'MANUAL' ||
    p.pause_id !== pause.pause_id ||
    p.scope_key !== pause.scope_key ||
    p.pause_ver !== pause.pause_ver
  ) {
    return '暂停已变化：请重新审阅';
  }
  return previewExpired(view, webNowUs);
}

/** Build resume-manual params strictly without require_kind or verify_audit_id (§4.7). */
export function buildResumeManualParams(
  pause: Pick<PreviewPause, 'pause_id' | 'pause_ver'>,
  reason: string,
): Readonly<{ pause_id: string; pause_ver: VerStr; reason: string }> {
  return Object.freeze({
    pause_id: pause.pause_id,
    pause_ver: pause.pause_ver,
    reason,
  });
}
