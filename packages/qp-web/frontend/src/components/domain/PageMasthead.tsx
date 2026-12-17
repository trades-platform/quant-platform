import { useContext, useEffect, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

import { APP_TITLE, RouteTitleSlot } from './routeTitle';

export interface PageMastheadProps {
  /** Breadcrumb links shown before the title in the top bar. */
  readonly eyebrow?: ReactNode;
  readonly title: string;
  /** Short status line shown in the compact page bar. */
  readonly sub?: ReactNode;
  readonly actions?: ReactNode;
}

/** Route title: the h1 (programmatic focus target) lives in the top bar; status and actions stay in a compact bar. */
export function PageMasthead({ eyebrow, title, sub, actions }: PageMastheadProps) {
  const slot = useContext(RouteTitleSlot);
  useEffect(() => {
    document.title = `${title} · ${APP_TITLE}`;
  }, [title]);

  const heading = (
    <>
      {eyebrow ? (
        <span className="qp-route-crumbs">
          {eyebrow}
          <span className="qp-route-sep" aria-hidden="true">
            /
          </span>
        </span>
      ) : null}
      <h1 className="qp-route-h1" tabIndex={-1}>
        {title}
      </h1>
    </>
  );
  const inline = slot === undefined;

  return (
    <>
      {slot ? createPortal(heading, slot) : null}
      {inline || sub || actions ? (
        <div className="qp-page-bar">
          {inline ? <div className="qp-route-title">{heading}</div> : null}
          {sub ? <p className="qp-page-bar-sub">{sub}</p> : null}
          {actions ? <div className="qp-page-bar-actions">{actions}</div> : null}
        </div>
      ) : null}
    </>
  );
}
