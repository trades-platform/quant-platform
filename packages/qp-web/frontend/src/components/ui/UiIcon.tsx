import type { LucideIcon } from 'lucide-react';

export interface UiIconProps {
  icon: LucideIcon;
  size?: 14 | 16 | 18;
  label?: string;
  className?: string;
}

export function UiIcon({ icon: Icon, size = 16, label, className }: UiIconProps) {
  const cls = className ? `qp-icon ${className}` : 'qp-icon';
  return (
    <Icon
      size={size}
      strokeWidth={1.75}
      className={cls}
      focusable="false"
      aria-hidden={label ? undefined : true}
      aria-label={label}
    />
  );
}
