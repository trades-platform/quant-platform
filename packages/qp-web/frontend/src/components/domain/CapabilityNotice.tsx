import { LockKeyhole } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';

import { CliCommandCard } from './CliCommandCard';

export interface CapabilityNoticeProps {
  /** Capability name from meta.exec.connected.capabilities, e.g. resume_preview. */
  readonly capability: string;
  /** What the operator wanted to do, e.g. "解除 MANUAL 暂停". */
  readonly action: string;
  readonly cli?: string;
}

/** Explains up front why an action is unavailable on this qp-exec (never "click then fail"). */
export function CapabilityNotice({ capability, action, cli }: CapabilityNoticeProps) {
  return (
    <div className="qp-capability" role="status">
      <p className="qp-capability-text">
        <UiIcon icon={LockKeyhole} size={16} />
        <span>
          此 qp-exec 未声明 <code>{capability}</code>，无法在网页{action}，请改用 CLI。
        </span>
      </p>
      {cli ? <CliCommandCard title={`${action} · CLI`} command={cli} /> : null}
    </div>
  );
}
