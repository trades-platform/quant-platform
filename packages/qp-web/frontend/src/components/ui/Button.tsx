import type { ButtonHTMLAttributes, Ref } from 'react';

export type ButtonVariant = 'default' | 'primary' | 'danger' | 'danger-outline' | 'ghost';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  ref?: Ref<HTMLButtonElement>;
  variant?: ButtonVariant;
  size?: 'md' | 'sm';
}

export function Button({ ref, variant = 'default', size = 'md', type = 'button', className, ...rest }: ButtonProps) {
  return (
    <button
      ref={ref}
      type={type}
      className={className ? `qp-btn ${className}` : 'qp-btn'}
      data-variant={variant}
      data-size={size}
      {...rest}
    />
  );
}
