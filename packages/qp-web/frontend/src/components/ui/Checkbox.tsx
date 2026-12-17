import * as CheckboxPrimitive from '@radix-ui/react-checkbox';
import { Check } from 'lucide-react';
import type { ComponentProps } from 'react';

import { UiIcon } from './UiIcon';

export function Checkbox({ className, ...rest }: ComponentProps<typeof CheckboxPrimitive.Root>) {
  return (
    <CheckboxPrimitive.Root className={className ? `qp-checkbox ${className}` : 'qp-checkbox'} {...rest}>
      <CheckboxPrimitive.Indicator className="qp-checkbox-mark">
        <UiIcon icon={Check} size={14} />
      </CheckboxPrimitive.Indicator>
    </CheckboxPrimitive.Root>
  );
}
