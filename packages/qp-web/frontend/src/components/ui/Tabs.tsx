import * as TabsPrimitive from '@radix-ui/react-tabs';
import type { ComponentProps } from 'react';

export const Tabs = TabsPrimitive.Root;

export function TabsList({ className, ...rest }: ComponentProps<typeof TabsPrimitive.List>) {
  return <TabsPrimitive.List className={className ? `qp-tabs-list ${className}` : 'qp-tabs-list'} {...rest} />;
}

/**
 * Radix focuses the trigger from its own `mousedown` handler. Chromium treats that scripted focus like keyboard focus
 * until a pointer interaction has been registered, so a click could draw the keyboard ring. The trigger is marked on
 * `pointerdown` (which precedes `mousedown`) and the mark is cleared on blur or on any key, so only keyboard focus
 * shows the ring (`.qp-tabs-trigger[data-pointer-focus]` in components.css).
 */
export function TabsTrigger({ className, onPointerDown, onKeyDown, onBlur, ...rest }: ComponentProps<typeof TabsPrimitive.Trigger>) {
  return (
    <TabsPrimitive.Trigger
      className={className ? `qp-tabs-trigger ${className}` : 'qp-tabs-trigger'}
      onPointerDown={(e) => {
        e.currentTarget.setAttribute('data-pointer-focus', '');
        onPointerDown?.(e);
      }}
      onKeyDown={(e) => {
        e.currentTarget.removeAttribute('data-pointer-focus');
        onKeyDown?.(e);
      }}
      onBlur={(e) => {
        e.currentTarget.removeAttribute('data-pointer-focus');
        onBlur?.(e);
      }}
      {...rest}
    />
  );
}

export function TabsContent({ className, ...rest }: ComponentProps<typeof TabsPrimitive.Content>) {
  return <TabsPrimitive.Content className={className ? `qp-tabs-content ${className}` : 'qp-tabs-content'} {...rest} />;
}
