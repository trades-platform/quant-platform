import * as SwitchPrimitive from '@radix-ui/react-switch';
import type { ComponentProps } from 'react';

export function Switch({ className, ...rest }: ComponentProps<typeof SwitchPrimitive.Root>) {
  return (
    <SwitchPrimitive.Root className={className ? `qp-switch ${className}` : 'qp-switch'} {...rest}>
      <SwitchPrimitive.Thumb className="qp-switch-thumb" />
    </SwitchPrimitive.Root>
  );
}
