import * as ToggleGroupPrimitive from '@radix-ui/react-toggle-group';
import type { ComponentProps } from 'react';

export function ToggleGroup({ className, ...rest }: ComponentProps<typeof ToggleGroupPrimitive.Root>) {
  return (
    <ToggleGroupPrimitive.Root className={className ? `qp-toggle-group ${className}` : 'qp-toggle-group'} {...rest} />
  );
}

export function ToggleGroupItem({ className, ...rest }: ComponentProps<typeof ToggleGroupPrimitive.Item>) {
  return <ToggleGroupPrimitive.Item className={className ? `qp-toggle-item ${className}` : 'qp-toggle-item'} {...rest} />;
}
