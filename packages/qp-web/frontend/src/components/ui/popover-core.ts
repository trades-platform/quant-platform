// Shared core for native `popover` layers positioned by floating-ui.
// The browser owns open/close (popovertarget, light dismiss, auto-popover exclusivity); React only mirrors
// the `toggle` event. Escape is handled here and its default action cancelled so that a popover nested in a
// modal <dialog> closes alone (the dialog never sees the close request).

import {
  autoUpdate,
  flip,
  offset,
  shift,
  size,
  useFloating,
  type Placement,
} from '@floating-ui/react-dom';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';

export const POPOVER_MIN_HEIGHT = 120;

export const popoverMiddleware = [
  offset(4),
  flip({ padding: 8 }),
  shift({ padding: 8 }),
  size({
    padding: 8,
    apply({ availableHeight, elements }) {
      elements.floating.style.maxHeight = `${Math.max(POPOVER_MIN_HEIGHT, availableHeight)}px`;
    },
  }),
];

const TABBABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * Move focus to the tabbable element after (or before) `from`, skipping `skip` (the popover itself) and staying
 * inside an open modal <dialog> when `from` is in one. Used when Tab closes a menu, because browsers order an
 * open popover right after its invoker and would otherwise leave focus on the trigger.
 */
export function focusAdjacentTabbable(from: HTMLElement, skip: HTMLElement | null, backwards: boolean): void {
  const scope: ParentNode = from.closest('dialog[open]') ?? document;
  const list = Array.from(scope.querySelectorAll<HTMLElement>(TABBABLE)).filter(
    (el) =>
      el.tabIndex >= 0 &&
      !(skip && skip.contains(el)) &&
      !el.closest('[inert], [popover]:not(:popover-open)') &&
      (typeof el.checkVisibility === 'function' ? el.checkVisibility() : true),
  );
  const idx = list.indexOf(from);
  const next = backwards ? list[idx - 1] : list[idx + 1];
  (next ?? from).focus();
}

interface ToggleLike extends Event {
  readonly newState?: string;
}

export interface NativePopover {
  readonly id: string;
  readonly open: boolean;
  readonly placement: Placement;
  readonly isPositioned: boolean;
  readonly floatingStyles: CSSProperties;
  readonly triggerEl: HTMLButtonElement | null;
  readonly setTrigger: (el: HTMLButtonElement | null) => void;
  readonly setFloating: (el: HTMLElement | null) => void;
  readonly hide: () => void;
}

export function useNativePopover(
  placement: Placement = 'bottom-start',
  onOpenChange?: (open: boolean) => void,
): NativePopover {
  const id = `qp-pop-${useId().replace(/[^A-Za-z0-9_-]/g, '')}`;
  const [open, setOpen] = useState(false);
  const [triggerEl, setTrigger] = useState<HTMLButtonElement | null>(null);
  const [floatingEl, setFloating] = useState<HTMLElement | null>(null);
  const onOpenChangeRef = useRef(onOpenChange);

  useLayoutEffect(() => {
    onOpenChangeRef.current = onOpenChange;
  });

  const floatingApi = useFloating({
    placement,
    strategy: 'fixed',
    open,
    middleware: popoverMiddleware,
    whileElementsMounted: autoUpdate,
    elements: { reference: triggerEl, floating: open ? floatingEl : null },
  });

  useEffect(() => {
    const el = floatingEl;
    if (!el) return undefined;
    const onToggle = (evt: Event) => {
      const next = (evt as ToggleLike).newState === 'open';
      setOpen(next);
      onOpenChangeRef.current?.(next);
      if (!next) {
        const active = document.activeElement;
        const lost = active === null || active === document.body || el.contains(active);
        if (lost && triggerEl && triggerEl.isConnected) triggerEl.focus();
      }
    };
    const onKeyDown = (evt: KeyboardEvent) => {
      if (evt.key !== 'Escape') return;
      evt.preventDefault();
      evt.stopPropagation();
      el.hidePopover();
    };
    el.addEventListener('toggle', onToggle);
    el.addEventListener('keydown', onKeyDown);
    return () => {
      el.removeEventListener('toggle', onToggle);
      el.removeEventListener('keydown', onKeyDown);
    };
  }, [floatingEl, triggerEl]);

  const hide = useCallback(() => {
    if (floatingEl && floatingEl.isConnected) {
      try {
        floatingEl.hidePopover();
      } catch {
        // Already hidden or detached.
      }
    }
  }, [floatingEl]);

  return {
    id,
    open,
    placement: floatingApi.placement,
    isPositioned: floatingApi.isPositioned,
    floatingStyles: floatingApi.floatingStyles,
    triggerEl,
    setTrigger,
    setFloating,
    hide,
  };
}
