import { Check, CircleAlert, Info } from 'lucide-react';

import { UiIcon } from './UiIcon';

export type NoticeTone = 'info' | 'ok' | 'error';

/**
 * Non-business live region (e.g. "已复制"). The region stays mounted so screen readers announce changes;
 * write results never go here — they live in the persistent ReceiptDock.
 */
export function Notice({ tone = 'info', text }: { tone?: NoticeTone; text: string | null }) {
  const icon = tone === 'ok' ? Check : tone === 'error' ? CircleAlert : Info;
  return (
    <span
      className="qp-notice"
      data-tone={tone}
      role={tone === 'error' ? 'alert' : 'status'}
      aria-live={tone === 'error' ? 'assertive' : 'polite'}
      data-empty={text ? undefined : 'true'}
    >
      {text ? (
        <>
          <UiIcon icon={icon} size={14} />
          <span>{text}</span>
        </>
      ) : null}
    </span>
  );
}
