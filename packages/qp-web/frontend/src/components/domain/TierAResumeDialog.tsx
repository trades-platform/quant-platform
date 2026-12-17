import { DoorOpen, ShieldAlert } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';

import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink, useView } from '@/hooks/useRealtime';
import { buildViewKey } from '@/lib/api';
import type { ResumePreviewData, RiskAndQueuesData } from '@/lib/types';

import { StatusPill } from './StatusPill';

const SHORT_STR = /^[!-~](?:[ -~]{0,62}[!-~])?$/;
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
  const key = buildViewKey('resume_preview', { pause_id: pause.pause_id, pause_ver: pause.pause_ver });
  const preview = useView<ResumePreviewData>(key);
  const [reason, setReason] = useState('');
  const [acked, setAcked] = useState(false);
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    queueMicrotask(() => cancelBtnRef.current?.focus());
  }, []);

  const d = preview.data;
  const reasonOk = SHORT_STR.test(reason);
  let blockReason: string | null = null;
  if (link.writesLocked) blockReason = '控制台已升级，请刷新页面后再操作';
  else if (!link.live) blockReason = '当前连接非实时或视图已过期，禁止开门解除暂停';
  else if (preview.status !== 'ready' || !d) blockReason = '等待新鲜的影响预览快照…';
  else if (!d.complete) blockReason = `预览不完整（${d.incomplete_reason ?? 'UNKNOWN'}）：只能通过主机 CLI 解除`;
  else if (d.pause.kind !== 'MANUAL') blockReason = 'Web 仅允许解除 MANUAL 暂停，其余种类请走主机 CLI';

  const canConfirm = blockReason === null && reasonOk && acked;

  return (
    <Dialog
      open={Boolean(pause)}
      onClose={onClose}
      tier="A"
      title={`［开门］解除 MANUAL 暂停 · ${pause.pause_id}`}
      titleIcon={<UiIcon icon={DoorOpen} size={18} />}
      footer={
        <>
          <Button ref={cancelBtnRef} variant="default" onClick={onClose} autoFocus>
            取消
          </Button>
          <Button variant="danger" disabled={!canConfirm} onClick={onClose}>
            确认解除（需双锁复验）
          </Button>
        </>
      }
    >
      <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--fg-2)]">
        <StatusPill kind="DANGER" text="开门 · 仅限 MANUAL" />
        <span>范围：</span>
        <code className="font-mono text-[var(--fg)]">{pause.scope_key}</code>
        <span>· 版本</span>
        <code className="font-mono text-[var(--fg)]">v{pause.pause_ver}</code>
        {d?.last_gate ? <StatusPill kind="UNKNOWN" text="这是该范围最后一道门" /> : null}
      </div>

      <p className="m-0 text-[13px] leading-5 text-[var(--fg-2)]">
        只解除这一条 MANUAL 暂停；不修改其他暂停、屏障、冻结或核验水位。跨账户互锁与价格护栏仍逐笔判定。
      </p>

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
        <div className="qp-empty-line">正在获取 `resume_preview` 影响路径…</div>
      )}

      {d ? (
        <div className="text-xs text-[var(--fg-3)]">
          其他生效暂停：{d.other_pauses.length} 条 · 证据摘要{' '}
          <code className="font-mono text-[var(--fg-2)]">{d.evidence_digest.slice(0, 20)}…</code>
        </div>
      ) : null}

      <div className="flex flex-col gap-1.5">
        <label htmlFor="qp-resume-reason" className="text-xs font-semibold text-[var(--fg)]">
          解除原因（1–64 个 ASCII 可打印字符，Enter 不提交）
        </label>
        <input
          id="qp-resume-reason"
          className="qp-input"
          value={reason}
          maxLength={64}
          placeholder="例如 operator-manual"
          aria-invalid={reason !== '' && !reasonOk ? 'true' : undefined}
          onChange={(e) => setReason(e.currentTarget.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') e.preventDefault();
          }}
        />
        <div className="qp-chip-row">
          {PRESETS.map((preset) => (
            <button key={preset} type="button" className="qp-chip-btn" onClick={() => setReason(preset)}>
              {preset}
            </button>
          ))}
        </div>
      </div>

      <label className="qp-ack-box">
        <input type="checkbox" checked={acked} onChange={(e) => setAcked(e.currentTarget.checked)} />
        <span className="inline-flex items-start gap-2">
          <UiIcon icon={ShieldAlert} size={16} />
          <span>
            {d?.last_gate
              ? '我已核对影响路径：这是该范围最后一道门，确认后上方标为「可立即下单」的策略路径将恢复派单。'
              : '我已核对影响路径与剩余门控，确认解除此 MANUAL 暂停。'}
          </span>
        </span>
      </label>

      {blockReason ? (
        <p className="qp-why" role="status">
          {blockReason}
        </p>
      ) : null}
    </Dialog>
  );
}
