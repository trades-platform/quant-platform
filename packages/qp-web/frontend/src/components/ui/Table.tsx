import type { HTMLAttributes, ReactNode, TdHTMLAttributes, ThHTMLAttributes } from 'react';

function cx(base: string, extra: string | undefined): string {
  return extra ? `${base} ${extra}` : base;
}

export function TableWrap({ children, className, ...rest }: HTMLAttributes<HTMLDivElement> & { children: ReactNode }) {
  return (
    <div className={cx('qp-table-wrap', className)} {...rest}>
      {children}
    </div>
  );
}

export function Table({ className, ...rest }: HTMLAttributes<HTMLTableElement>) {
  return <table className={cx('qp-table', className)} {...rest} />;
}

export function Th({ numeric = false, className, ...rest }: ThHTMLAttributes<HTMLTableCellElement> & { numeric?: boolean }) {
  return <th scope="col" className={numeric ? cx('is-num', className) : className} {...rest} />;
}

export function Td({ numeric = false, className, ...rest }: TdHTMLAttributes<HTMLTableCellElement> & { numeric?: boolean }) {
  return <td className={numeric ? cx('is-num', className) : className} {...rest} />;
}
