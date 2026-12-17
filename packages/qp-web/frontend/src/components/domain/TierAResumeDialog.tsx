import { useLink, useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import type { ResumePreviewData, RiskAndQueuesData } from '@/types/wire';

import { ConfirmWrite } from './ConfirmWrite';
import { StatusPill } from './StatusPill';

const PRESETS = ['operator-manual', 'risk-check', 'eod', 'restart-after-fix'] as const;

export interface TierAResumeDialogProps {
  pause: RiskAndQueuesData['pauses'][number] | null;
  onClose: () => void;
}

export function TierAResumeDialog({ pause, onClose }: TierAResumeDialogProps) {
  if (!pause) return null;
  return <TierAResumeDialogBody key={`${pause.pause_id}:${pause.pause_ver}`} pause={pause} onClose={onClose} />;
}

function TierAResumeDialogBody({
  pause,
  onClose,
}: {
  pause: RiskAndQueuesData['pauses'][number];
  onClose: () => void;
}) {
  const link = useLink();
  const key = viewKey('resume_preview', { pause_id: pause.pause_id, pause_ver: pause.pause_ver });
  const preview = useView<ResumePreviewData>(key);

  const d = preview.data;
  let blockReason: string | null = null;
  if (link.writesLocked) blockReason = '控制台已升级，请刷新页面后再操作';
  else if (!link.live) blockReason = '当前连接非实时或视图已过期，禁止开门解除暂停';
  else if (preview.status !== 'ready' || !d) blockReason = '等待新鲜的影响预览快照…';
  else if (!d.complete) blockReason = `预览不完整（${d.incomplete_reason ?? 'UNKNOWN'}）：只能通过主机 CLI 解除`;
  else if (d.pause.kind !== 'MANUAL') blockReason = 'Web 仅允许解除 MANUAL 暂停，其余种类请走主机 CLI';

  return (
    <ConfirmWrite
      open
      tier="A"
      title={`解除 MANUAL 暂停 · ${pause.pause_id}`}
      scopeKey={pause.scope_key}
      testId="tier-a-resume"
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
      onConfirm={onClose}
      onCancel={onClose}
    >
      {d ? (
        <div className="qp-table-wrap rounded-[3px] border border-[var(--line)]">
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
          其他生效暂停：{d.other_pauses.length} 条 · 证据摘要{' '}
          <code className="font-mono text-[var(--fg-2)]">{d.evidence_digest.slice(0, 20)}…</code>
        </div>
      ) : null}
    </ConfirmWrite>
  );
}
