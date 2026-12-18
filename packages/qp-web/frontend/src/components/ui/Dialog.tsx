import { X } from 'lucide-react';
import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  type KeyboardEventHandler,
  type ReactNode,
  type RefObject,
} from 'react';

import { Button } from './Button';
import { UiIcon } from './UiIcon';

export type DialogReturn = 'cancel' | 'confirm' | 'done';

export interface DialogProps {
  readonly open: boolean;
  /** Called on Esc, the close button or a footer action; never on backdrop click. */
  readonly onClose: (returnValue: DialogReturn) => void;
  readonly title: ReactNode;
  readonly titleIcon?: ReactNode;
  /** Impact summary; becomes the dialog's aria-describedby target. */
  readonly description?: ReactNode;
  readonly tier?: 'A' | 'B' | 'C' | undefined;
  readonly variant?: 'center' | 'sheet-left';
  /** While a write is in flight Esc and close are refused and the reason is shown. */
  readonly inFlight?: boolean;
  /** Element to focus after opening; defaults to the first form control, then the first focusable. */
  readonly initialFocusRef?: RefObject<HTMLElement | null>;
  readonly footer?: ReactNode;
  readonly headerExtra?: ReactNode;
  readonly onKeyDown?: KeyboardEventHandler<HTMLDialogElement>;
  readonly testId?: string | undefined;
  readonly children: ReactNode;
}

const FORM_CONTROL = 'input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled])';
const FOCUSABLE = `${FORM_CONTROL}, button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])`;

function initialFocusTarget(el: HTMLDialogElement, preferred: HTMLElement | null | undefined): HTMLElement | null {
  if (preferred && el.contains(preferred)) return preferred;
  const body = el.querySelector<HTMLElement>('.qp-dialog-body');
  return (
    body?.querySelector<HTMLElement>(FORM_CONTROL) ??
    body?.querySelector<HTMLElement>(FOCUSABLE) ??
    el.querySelector<HTMLElement>('.qp-dialog-foot button:not([disabled])') ??
    null
  );
}

function restoreFocus(target: HTMLElement | null): void {
  if (target && target.isConnected) {
    target.focus();
    return;
  }
  document.querySelector<HTMLElement>('main h1, h1')?.focus();
}

export function Dialog({
  open,
  onClose,
  title,
  titleIcon,
  description,
  tier,
  variant = 'center',
  inFlight = false,
  initialFocusRef,
  footer,
  headerExtra,
  onKeyDown,
  testId,
  children,
}: DialogProps) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  const inFlightRef = useRef(inFlight);
  const openRef = useRef(open);
  const titleId = useId();
  const descId = useId();

  useLayoutEffect(() => {
    onCloseRef.current = onClose;
    inFlightRef.current = inFlight;
    openRef.current = open;
  });

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      const active = document.activeElement;
      returnFocusRef.current = active instanceof HTMLElement && active !== document.body ? active : null;
      el.showModal();
      initialFocusTarget(el, initialFocusRef?.current)?.focus();
    } else if (!open && el.open) {
      el.close('done');
    }
  }, [open, initialFocusRef]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const onCancel = (evt: Event) => {
      // Esc: the UA never closes it directly; the owner decides, and IN_FLIGHT refuses.
      evt.preventDefault();
      if (!inFlightRef.current) onCloseRef.current('cancel');
    };
    const onNativeClose = () => {
      // The UA may still close a modal on its own (Chromium does on a repeated Esc after cancel was refused).
      // While the owner keeps it open, above all with a write in flight, reopen it so the wait state stays visible.
      if (openRef.current) {
        if (el.isConnected && !el.open) el.showModal();
        return;
      }
      restoreFocus(returnFocusRef.current);
    };
    el.addEventListener('cancel', onCancel);
    el.addEventListener('close', onNativeClose);
    return () => {
      el.removeEventListener('cancel', onCancel);
      el.removeEventListener('close', onNativeClose);
      if (el.open) {
        el.close('done');
        restoreFocus(returnFocusRef.current);
      }
    };
  }, []);

  return (
    <dialog
      ref={ref}
      className="qp-dialog"
      data-tier={tier}
      data-variant={variant}
      data-in-flight={inFlight ? 'true' : undefined}
      aria-labelledby={titleId}
      aria-describedby={description ? descId : undefined}
      onKeyDown={onKeyDown}
      data-testid={testId}
    >
      {open ? (
        <>
          <div className="qp-dialog-head">
            <h2 id={titleId} className="qp-dialog-title">
              {titleIcon}
              <span>{title}</span>
            </h2>
            {headerExtra}
            <Button
              variant="ghost"
              size="sm"
              className="qp-dialog-x"
              disabled={inFlight}
              onClick={() => onClose('cancel')}
              aria-label="关闭对话框"
            >
              <UiIcon icon={X} size={16} />
            </Button>
          </div>
          <div className="qp-dialog-body">
            {description ? (
              <div id={descId} className="qp-dialog-desc">
                {description}
              </div>
            ) : null}
            {children}
          </div>
          {footer || inFlight ? (
            <div className="qp-dialog-foot">
              {inFlight ? (
                <span className="qp-dialog-wait" role="status">
                  正在等待执行响应…
                </span>
              ) : null}
              {footer}
            </div>
          ) : null}
        </>
      ) : null}
    </dialog>
  );
}
