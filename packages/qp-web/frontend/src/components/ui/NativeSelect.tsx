import { ChevronDown } from 'lucide-react';
import type { Ref, SelectHTMLAttributes } from 'react';

import { UiIcon } from './UiIcon';

export interface NativeSelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  ref?: Ref<HTMLSelectElement>;
}

/** Native <select> with a decorative chevron; keyboard and screen-reader behaviour stay native. */
export function NativeSelect({ ref, className, children, ...rest }: NativeSelectProps) {
  return (
    <span className={className ? `qp-select ${className}` : 'qp-select'}>
      <select ref={ref} {...rest}>
        {children}
      </select>
      <UiIcon icon={ChevronDown} size={16} className="qp-select-chevron" />
    </span>
  );
}
