import type { ReactNode } from 'react';

export interface PageMastheadProps {
  readonly eyebrow?: ReactNode;
  readonly title: string;
  readonly sub?: ReactNode;
  readonly actions?: ReactNode;
}

/** Page header: eyebrow, serif h1 (programmatic focus target), one-line description, ≤1 primary action. */
export function PageMasthead({ eyebrow, title, sub, actions }: PageMastheadProps) {
  return (
    <div className="qp-masthead">
      <div>
        {eyebrow ? <p className="qp-eyebrow">{eyebrow}</p> : null}
        <h1 className="qp-page-title" tabIndex={-1}>
          {title}
        </h1>
        {sub ? <p className="qp-masthead-sub">{sub}</p> : null}
      </div>
      {actions ? <div className="qp-masthead-actions">{actions}</div> : null}
    </div>
  );
}
