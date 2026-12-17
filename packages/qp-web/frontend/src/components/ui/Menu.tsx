import type { Placement } from '@floating-ui/react-dom';
import type { LucideIcon } from 'lucide-react';
import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';

import { focusAdjacentTabbable, useNativePopover } from './popover-core';
import { UiIcon } from './UiIcon';

export interface MenuItemDef {
  readonly key: string;
  /** Verb + object, e.g. "暂停账户 acc1…". Menus only navigate to a confirmation, never execute a write. */
  readonly label: string;
  readonly icon?: LucideIcon;
  readonly onSelect?: () => void;
  readonly disabled?: boolean;
  /** Shown under a disabled item and linked via aria-describedby. */
  readonly disabledReason?: string;
}

export interface MenuProps {
  readonly trigger: ReactNode;
  readonly triggerLabel?: string;
  readonly triggerVariant?: 'default' | 'ghost';
  readonly triggerSize?: 'md' | 'sm';
  readonly items: readonly MenuItemDef[];
  readonly placement?: Placement;
}

function nextIndex(cur: number, delta: number, len: number): number {
  return (((cur + delta) % len) + len) % len;
}

export function Menu({
  trigger,
  triggerLabel,
  triggerVariant = 'default',
  triggerSize = 'md',
  items,
  placement = 'bottom-start',
}: MenuProps) {
  const [active, setActive] = useState(0);
  const { id, open, placement: side, isPositioned, floatingStyles, triggerEl, setTrigger, setFloating, hide } =
    useNativePopover(placement, (next) => {
      if (next) setActive(0);
    });
  const triggerId = `${id}-t`;
  const reasonPrefix = useId();
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  // Menu button pattern: opening moves focus to the first item.
  useEffect(() => {
    if (open && isPositioned) itemRefs.current[0]?.focus();
  }, [open, isPositioned]);

  const focusAt = (idx: number) => {
    setActive(idx);
    itemRefs.current[idx]?.focus();
  };

  const onKeyDown = (evt: KeyboardEvent<HTMLDivElement>) => {
    const len = items.length;
    if (len === 0) return;
    switch (evt.key) {
      case 'ArrowDown':
        evt.preventDefault();
        focusAt(nextIndex(active, 1, len));
        return;
      case 'ArrowUp':
        evt.preventDefault();
        focusAt(nextIndex(active, -1, len));
        return;
      case 'Home':
        evt.preventDefault();
        focusAt(0);
        return;
      case 'End':
        evt.preventDefault();
        focusAt(len - 1);
        return;
      case 'Tab':
        // Close and move on from the trigger (forward or, with Shift, backward).
        evt.preventDefault();
        hide();
        if (triggerEl) focusAdjacentTabbable(triggerEl, evt.currentTarget, evt.shiftKey);
        return;
      default:
        break;
    }
    if (evt.key.length === 1 && !evt.ctrlKey && !evt.metaKey && !evt.altKey) {
      const ch = evt.key.toLocaleLowerCase();
      for (let step = 1; step <= len; step += 1) {
        const idx = nextIndex(active, step, len);
        if (items[idx]?.label.toLocaleLowerCase().startsWith(ch)) {
          evt.preventDefault();
          focusAt(idx);
          return;
        }
      }
    }
  };

  const activate = (item: MenuItemDef) => {
    if (item.disabled) return;
    hide();
    item.onSelect?.();
  };

  return (
    <>
      <button
        ref={setTrigger}
        id={triggerId}
        type="button"
        className="qp-btn"
        data-variant={triggerVariant}
        data-size={triggerSize}
        popoverTarget={id}
        aria-haspopup="menu"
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
        role="menu"
        aria-labelledby={triggerId}
        className="qp-popover qp-menu"
        data-placement={side}
        data-positioned={isPositioned ? '' : undefined}
        style={floatingStyles}
        onKeyDown={onKeyDown}
      >
        {open
          ? items.map((item, idx) => {
              const reasonId = item.disabled && item.disabledReason ? `${reasonPrefix}-${item.key}` : undefined;
              return (
                <button
                  key={item.key}
                  ref={(el) => {
                    itemRefs.current[idx] = el;
                  }}
                  type="button"
                  role="menuitem"
                  className="qp-menu-item"
                  tabIndex={idx === active ? 0 : -1}
                  aria-disabled={item.disabled ? true : undefined}
                  aria-describedby={reasonId}
                  onFocus={() => setActive(idx)}
                  onClick={() => activate(item)}
                >
                  {item.icon ? <UiIcon icon={item.icon} size={16} /> : null}
                  <span className="qp-menu-text">
                    <span>{item.label}</span>
                    {reasonId ? (
                      <span id={reasonId} className="qp-menu-reason">
                        {item.disabledReason}
                      </span>
                    ) : null}
                  </span>
                </button>
              );
            })
          : null}
      </div>
    </>
  );
}
