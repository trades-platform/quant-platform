import { X } from 'lucide-react';
import { useEffect, useId, useRef, type ReactNode } from 'react';

import { Button } from './Button';
import { UiIcon } from './UiIcon';

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title: string;
  titleIcon?: ReactNode;
  tier?: 'A' | 'B' | 'C';
  inFlight?: boolean;
  footer: ReactNode;
  children: ReactNode;
}

export function Dialog({ open, onClose, title, titleIcon, tier, inFlight = false, footer, children }: DialogProps) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      returnFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      el.showModal();
    } else if (!open && el.open) {
      el.close('done');
    }
  }, [open]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const onCancel = (evt: Event) => {
      evt.preventDefault();
      if (!inFlight) onClose();
    };
    const onNativeClose = () => {
      const target = returnFocusRef.current;
      if (target && target.isConnected) {
        target.focus();
      } else {
        document.querySelector<HTMLElement>('h1')?.focus();
      }
    };
    el.addEventListener('cancel', onCancel);
    el.addEventListener('close', onNativeClose);
    return () => {
      el.removeEventListener('cancel', onCancel);
      el.removeEventListener('close', onNativeClose);
    };
  }, [inFlight, onClose]);

  if (!open) return null;

  return (
    <dialog ref={ref} className="qp-dialog" data-tier={tier} aria-labelledby={titleId}>
      <div className="qp-dialog-head">
        <h2 id={titleId} className="qp-dialog-title">
          {titleIcon}
          <span>{title}</span>
        </h2>
        <Button variant="ghost" size="sm" disabled={inFlight} onClick={onClose} aria-label="关闭对话框">
          <UiIcon icon={X} size={16} />
        </Button>
      </div>
      <div className="qp-dialog-body">{children}</div>
      <div className="qp-dialog-foot">{footer}</div>
    </dialog>
  );
}
