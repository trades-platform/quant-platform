import { Database, Fingerprint, Network, Tag } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';
import { envKind } from '@/lib/domain';

export interface IdentityChipProps {
  readonly env: string;
  readonly group: string;
  readonly dbId: string | null;
  readonly bootSeq: string | null;
}

/** Environment identity: env → group → db tail-6 → boot. Never hidden; scrolls horizontally when narrow. */
export function IdentityChip({ env, group, dbId, bootSeq }: IdentityChipProps) {
  const dbTail = dbId && dbId.length >= 6 ? `…${dbId.slice(-6)}` : '—';
  return (
    <span className="qp-ident" data-env-kind={envKind(env)} title={dbId ? `db_id: ${dbId}` : undefined}>
      <span className="qp-ident-env">
        <UiIcon icon={Tag} size={14} />
        <span>{env.toUpperCase()}</span>
      </span>
      <span className="qp-ident-part">
        <UiIcon icon={Network} size={14} />
        <span>{group}</span>
      </span>
      <span className="qp-ident-part font-mono">
        <UiIcon icon={Database} size={14} />
        <span>db {dbTail}</span>
      </span>
      <span className="qp-ident-part font-mono">
        <UiIcon icon={Fingerprint} size={14} />
        <span>boot {bootSeq ?? '—'}</span>
      </span>
    </span>
  );
}
