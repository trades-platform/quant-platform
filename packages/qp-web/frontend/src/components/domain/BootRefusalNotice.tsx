// Why the last qp-exec start was refused (run/boot_refusal.json via GET /api/config/boot-refusal): code, reason and
// per-item details (e.g. accounts whose capital cap is below their activated allocations), with where to fix it.
// Shown while qp-exec is offline (ribbon) and on /settings.

import { OctagonAlert } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link } from 'react-router';

import { UiIcon } from '@/components/ui/UiIcon';
import { fetchBootRefusal, type BootRefusal } from '@/lib/api';

const POLL_MS = 5_000;

const CODE_TEXT: Readonly<Record<string, string>> = {
  E_CONFIG_UNACCEPTED: '有尚未接受的执行配置变更（资金上限、算法、账户托管等）',
  E_CONFIG_MANAGED_EDITED: 'qp.managed.toml 的执行配置被手工修改，需重新接受',
  E_CAPITAL_CAP_BELOW_ALLOCATION: '资金上限低于已激活策略的分配',
  E_CONFIG_INVALID: '配置无法加载',
  E_SECRETS: '秘钥不可用',
  E_OUTER_JOB: '在外层 Job 中启动被拒',
};

function detailText(d: Readonly<Record<string, unknown>>): string {
  return Object.entries(d)
    .filter(([, v]) => v !== null && v !== undefined && typeof v !== 'object')
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(' · ');
}

export function useBootRefusal(enabled: boolean): BootRefusal | null {
  const [rec, setRec] = useState<BootRefusal | null>(null);
  useEffect(() => {
    if (!enabled) return undefined;
    let alive = true;
    const tick = () => {
      void fetchBootRefusal().then((r) => {
        if (alive) setRec(r);
      });
    };
    tick();
    const id = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [enabled]);
  return enabled ? rec : null;
}

export function BootRefusalNotice({ refusal, settingsLink = true }: { refusal: BootRefusal | null; settingsLink?: boolean }) {
  if (refusal === null) return null;
  return (
    <div className="qp-hold-banner" role="alert" data-testid="boot-refusal" data-code={refusal.code}>
      <div className="qp-hold-banner-body flex-col items-start gap-1">
        <span className="inline-flex items-center gap-2">
          <UiIcon icon={OctagonAlert} size={18} />
          <span>
            qp-exec 启动被拒（BOOT_REFUSED · <code>{refusal.code}</code>）：{CODE_TEXT[refusal.code] ?? '见下方原因'}
            {refusal.launch_key ? <span className="qp-muted"> · 启动尝试 …{refusal.launch_key.slice(-6)}</span> : null}
          </span>
        </span>
        <span className="whitespace-pre-wrap text-[13px]" data-testid="boot-refusal-reason">
          {refusal.reason}
        </span>
        {refusal.details.length > 0 ? (
          <ul className="m-0 pl-5 text-[13px]" data-testid="boot-refusal-details">
            {refusal.details.map((d, i) => (
              <li key={i}>{detailText(d)}</li>
            ))}
          </ul>
        ) : null}
      </div>
      {settingsLink ? (
        <Link to="/settings" className="qp-btn" data-size="sm">
          <span>去平台配置修复</span>
        </Link>
      ) : null}
    </div>
  );
}
