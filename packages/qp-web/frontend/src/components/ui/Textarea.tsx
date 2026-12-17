import type { Ref, TextareaHTMLAttributes } from 'react';

export interface TextareaProps extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  ref?: Ref<HTMLTextAreaElement>;
}

export function Textarea({ ref, className, ...rest }: TextareaProps) {
  return <textarea ref={ref} className={className ? `qp-textarea ${className}` : 'qp-textarea'} {...rest} />;
}
