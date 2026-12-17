import type { InputHTMLAttributes, Ref } from 'react';

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  ref?: Ref<HTMLInputElement>;
}

export function Input({ ref, className, type = 'text', ...rest }: InputProps) {
  return <input ref={ref} type={type} className={className ? `qp-input ${className}` : 'qp-input'} {...rest} />;
}
