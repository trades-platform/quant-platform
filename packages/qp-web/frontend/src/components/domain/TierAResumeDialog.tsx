import { RefreshCw } from 'lucide-react';
import { useState } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useClock, useEngine, useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { buildResumeManualParams, previewExpired } from '@/lib/domain/preview';
import type { VerStr } from '@/lib/num';
import { buildWriteContext, type SubmitWriteResult } from '@/lib/writes';
import { resumeSecondLock } from '@/lib/writes/submit';
import type { PauseKind, ResumePreviewData } from '@/types/wire';

import { ConfirmWrite } from './ConfirmWrite';
import { StatusPill } from './StatusPill';

const PRESETS = ['operator-manual', 'risk-check', 'eod', 'restart-after-fix'] as const;

/** The four pause fields the operator is about to resume (from risk_and_queues or a preview). */
export interface ResumeManualPause {
  readonly pause_id: string;
  readonly pause_ver: VerStr;
  readonly scope_key: string;
  readonly kind: PauseKind;
}

export interface ResumeManualDialogProps {
  readonly pause: ResumeManualPause | null;
  readonly onClose: () => void;
  readonly onSettled?: (result: SubmitWriteResult) => void;
  readonly testId?: string;
}

export function resumePreviewKey(pause: Pick<ResumeManualPause, 'pause_id' | 'pause_ver'>): string {
  return viewKey('resume_preview', { pause_id: pause.pause_id, pause_ver: pause.pause_ver });
}

/**
 * Tier A "解除 MANUAL 暂停" with the §4.7 double lock:
 *   1. subscribe `resume_preview?pause_id&pause_ver` and pin the reviewed `evidence_digest`;
 *   2. on confirm: fence+1, cache-bypassing `POST /api/actions/resume-preview {.., expect_digest}` and only when
 *      every check passes `POST /api/actions/resume-manual` (params never carry require_kind / verify_audit_id).
 * Shared by overview, strategy-detail and control (re-exported from `features/resume-manual`).
 */
export function ResumeManualDialog({ pause, onClose, onSettled, testId = 'resume-manual' }: ResumeManualDialogProps) {
  if (!pause) return null;
  return (
    <ResumeManualBody
      key={`${pause.pause_id}:${pause.pause_ver}`}
      pause={pause}
      onClose={onClose}
      onSettled={onSettled}
      testId={testId}
    />
  );
}

export interface TierAResumeDialogProps {
  pause: ResumeManualPause | null;
  onClose: () => void;
}

/** Overview entry point; same dialog as `features/resume-manual`. */
export function TierAResumeDialog({ pause, onClose }: TierAResumeDialogProps) {
  return <ResumeManualDialog pause={pause} onClose={onClose} testId="tier-a-resume" />;
}

function ResumeManualBody({
  pause,
  onClose,
  onSettled,
  testId,
}: {
  pause: ResumeManualPause;
  onClose: () => void;
  onSettled: ((result: SubmitWriteResult) => void) | undefined;
  testId: string;
}) {
  const engine = useEngine();
  const clock = useClock();
  const key = resumePreviewKey(pause);
  const preview = useView<ResumePreviewData>(key);
  const d = preview.data;

  // Lock 1: pin the digest the operator reviews; a different digest later means "re-review".
  const [pinned, setPinned] = useState<string | null>(null);
  const [review, setReview] = useState(0);
  if (pinned === null && d && preview.status === 'ready' && !preview.stale) {
    setPinned(d.evidence_digest);
  }
  const digestChanged = pinned !== null && d !== undefined && d.evidence_digest !== pinned;

  let blockReason: string | null;
  if (!d || pinned === null) blockReason = '等待新鲜的影响预览快照…';
  else if (d.pause.pause_id !== pause.pause_id || d.pause.pause_ver !== pause.pause_ver || d.pause.scope_key !== pause.scope_key)
    blockReason = '暂停已变化：请关闭后按最新暂停重新审阅';
  else if (d.pause.kind !== 'MANUAL' || pause.kind !== 'MANUAL') blockReason = 'Web 仅允许解除 MANUAL 暂停，其余种类请走主机 CLI';
  else if (!d.complete) blockReason = `预览不完整（${d.incomplete_reason ?? 'UNKNOWN'}）：只能通过主机 CLI 解除`;
  else if (digestChanged) blockReason = '影响预览已变化（证据摘要不同）：请按最新预览重新审阅';
  else blockReason = previewExpired(d, clock.webNowUs);

  const preflight = async (): Promise<string | null> => {
    if (pinned === null) return '等待新鲜的影响预览快照…';
    const shown = engine.getViewSnapshot<ResumePreviewData>(key);
    return resumeSecondLock({
      pause: { pause_id: pause.pause_id, kind: pause.kind, scope_key: pause.scope_key, pause_ver: pause.pause_ver },
      previewKey: key,
      pinnedDigest: pinned,
      shown: { meta: shown.meta, data: shown.data },
      refetch: (keys) => engine.refetch(keys),
      instanceNow: () => {
        const hello = engine.getLinkSnapshot().hello;
        return hello ? { web_instance: hello.web_instance, cache_epoch: hello.cache_epoch, boot_seq: hello.boot_seq } : null;
      },
      ctxNow: () => buildWriteContext(engine.getLinkSnapshot().meta),
      webNowUs: () => engine.getClockSnapshot().webNowUs,
    });
  };

  return (
    <ConfirmWrite
      // Re-reviewing a changed preview is a fresh review: new acknowledgement, new request_key.
      key={review}
      open
      tier="A"
      title={`解除 MANUAL 暂停 · ${pause.pause_id}`}
      scopeKey={pause.scope_key}
      testId={testId}
      summary={
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--fg-2)]">
            <StatusPill kind="DANGER" text="开门 · 仅限 MANUAL" />
            <span>· 版本</span>
            <code className="font-mono text-[var(--fg)]">v{pause.pause_ver}</code>
            {d?.last_gate ? <StatusPill kind="UNKNOWN" text="这是该范围最后一道门" /> : null}
          </div>
          <p className="m-0 text-[13px] leading-5 text-[var(--fg-2)]">
            只解除这一条 MANUAL 暂停；不修改其他暂停、屏障、冻结或核验水位。跨账户互锁与价格护栏仍逐笔判定。
          </p>
        </div>
      }
      confirmLabel="确认解除（需双锁复验）"
      reasonPresets={PRESETS}
      riskAckText={
        d?.last_gate
          ? '我已核对影响路径：这是该范围最后一道门，确认后上方标为「可立即下单」的策略路径将恢复派单。'
          : '我已核对影响路径与剩余门控，确认解除此 MANUAL 暂停。'
      }
      disabledReason={blockReason}
      write={{
        route: 'resume-manual',
        params: (reason) => buildResumeManualParams(pause, reason ?? ''),
        requiredViews: [key],
        views: { [key]: preview },
        preflight,
        preflightText: '正在复验影响预览（第二道锁：重新取证并核对证据摘要）…',
        onSettled,
      }}
      onCancel={onClose}
    >
      {digestChanged ? (
        <div className="qp-why flex flex-wrap items-center justify-between gap-2" role="alert" data-testid="resume-digest-changed">
          <span>影响预览已变化：证据摘要与审阅时不同，请核对下方最新影响路径后重新审阅。</span>
          <Button size="sm" onClick={() => {
              setPinned(d.evidence_digest);
              setReview((n) => n + 1);
            }} data-testid="resume-rereview">
            <UiIcon icon={RefreshCw} size={14} />
            <span>按最新预览重新审阅</span>
          </Button>
        </div>
      ) : null}
      {d ? (
        <div className="qp-table-wrap rounded-[3px] border border-[var(--line)]" tabIndex={0} role="region" aria-label="受影响路径">
          <table className="qp-table">
            <thead>
              <tr>
                <th>受影响路径（策略 / book / 账户）</th>
                <th>当前目标</th>
                <th>新目标</th>
                <th>命中屏障腿</th>
              </tr>
            </thead>
            <tbody>
              {d.paths.map((p) => (
                <tr key={`${p.strategy_id}:${p.book}:${p.account_id}`}>
                  <td className="font-mono">
                    {p.strategy_id} / {p.book} / {p.account_id}
                  </td>
                  <td>
                    {p.may_trade ? (
                      <StatusPill kind="UNKNOWN" text="可立即下单" />
                    ) : (
                      <span className="text-[var(--fg-2)]">{p.blockers.join(', ') || '阻塞'}</span>
                    )}
                  </td>
                  <td>{p.open_for_new ? '可接受' : p.new_target_blockers.join(', ') || '受阻'}</td>
                  <td className="font-mono text-xs">
                    {p.legs
                      .map((l) => (l.barrier_id ? `${l.symbol} (#${l.barrier_id}@${l.barrier_state_ver})` : l.symbol))
                      .join(' · ')}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="qp-empty-line">正在获取 resume_preview 影响路径…</div>
      )}

      {d ? (
        <div className="text-xs text-[var(--fg-3)]">
          其他生效暂停：{d.other_pauses.length} 条 · 已钉住证据摘要{' '}
          <code className="font-mono text-[var(--fg-2)]" data-testid="resume-pinned-digest">
            {(pinned ?? d.evidence_digest).slice(0, 20)}…
          </code>
        </div>
      ) : null}
    </ConfirmWrite>
  );
}
