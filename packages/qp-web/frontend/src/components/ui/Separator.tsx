import * as SeparatorPrimitive from '@radix-ui/react-separator';
import type { ComponentProps } from 'react';

export function Separator({ className, ...rest }: ComponentProps<typeof SeparatorPrimitive.Root>) {
  return <SeparatorPrimitive.Root className={className ? `qp-separator ${className}` : 'qp-separator'} {...rest} />;
}
