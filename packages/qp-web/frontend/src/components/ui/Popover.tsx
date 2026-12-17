import type { Placement } from '@floating-ui/react-dom';
import type { ButtonHTMLAttributes, ReactNode } from 'react';

import { useNativePopover } from './popover-core';

export interface PopoverProps {
  /** Content of the single trigger button. */
  readonly trigger: ReactNode;
  readonly triggerLabel?: string;
  readonly triggerVariant?: 'default' | 'ghost' | 'primary';
  readonly triggerSize?: 'md' | 'sm';
  readonly triggerProps?: Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'type' | 'popoverTarget' | 'children'>;
  /** Accessible name of the floating panel. */
  readonly label: string;
  readonly placement?: Placement;
  readonly className?: string;
  readonly children: ReactNode;
}

export function Popover({
  trigger,
  triggerLabel,
  triggerVariant = 'default',
  triggerSize = 'md',
  triggerProps,
  label,
  placement = 'bottom-start',
  className,
  children,
}: PopoverProps) {
  const { id, open, placement: side, isPositioned, floatingStyles, setTrigger, setFloating } =
    useNativePopover(placement);
  return (
    <>
      <button
        {...triggerProps}
        ref={setTrigger}
        type="button"
        className="qp-btn"
        data-variant={triggerVariant}
        data-size={triggerSize}
        popoverTarget={id}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={id}
        aria-label={triggerLabel}
      >
        {trigger}
      </button>
      <div
        ref={setFloating}
        id={id}
        popover="auto"
        role="dialog"
        aria-label={label}
        className={className ? `qp-popover ${className}` : 'qp-popover'}
        data-placement={side}
        data-positioned={isPositioned ? '' : undefined}
        style={floatingStyles}
      >
        {open ? children : null}
      </div>
    </>
  );
}
