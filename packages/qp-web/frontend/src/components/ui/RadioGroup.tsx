import * as RadioGroupPrimitive from '@radix-ui/react-radio-group';
import type { ComponentProps } from 'react';

export function RadioGroup({ className, ...rest }: ComponentProps<typeof RadioGroupPrimitive.Root>) {
  return <RadioGroupPrimitive.Root className={className ? `qp-radio-group ${className}` : 'qp-radio-group'} {...rest} />;
}

export function RadioGroupItem({ className, ...rest }: ComponentProps<typeof RadioGroupPrimitive.Item>) {
  return (
    <RadioGroupPrimitive.Item className={className ? `qp-radio ${className}` : 'qp-radio'} {...rest}>
      <RadioGroupPrimitive.Indicator className="qp-radio-dot" />
    </RadioGroupPrimitive.Item>
  );
}
