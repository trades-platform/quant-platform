import { html } from '../lib/preact.js';
import { fmtAgeDec } from '../lib/time.js';
import { Placeholder, StatusBadge } from './status.js';

function freshText(v) {
  if (!v.meta) return null;
  const age = fmtAgeDec(v.meta.age_ms);
  return `ver ${v.meta.ver} · ${age}`;
}

/**
 * A data card bound to one view result. NOT_LOADED/ERROR never render children as if data were empty; STALE keeps
 * the last known data visible but scoped (reassurance colours off, alarms kept).
 */
export function Card({ title, v, children, testid, actions }) {
  const stale = !v || v.state !== 'LIVE';
  const body = !v
    ? children
    : v.state === 'NOT_LOADED'
      ? html`<p><${Placeholder} kind="NOT_LOADED" /></p>`
      : v.state === 'ERROR'
        ? html`<p><${StatusBadge} kind="STALE" text="读取失败" /> <${Placeholder} kind="NOT_LOADED" /></p>`
        : children;
  return html`<article class=${stale && v ? 'qp-card is-stale' : 'qp-card'} data-stale=${stale && v ? 'true' : 'false'}
      data-view=${v?.key} data-testid=${testid}>
    <header>
      <h2>${title}</h2>
      ${actions ?? null}
      ${v && v.state === 'STALE' ? html`<${StatusBadge} kind="STALE" text=${v.meta?.stale_reason ? `STALE · ${v.meta.stale_reason}` : 'STALE'} />` : null}
      ${v?.meta ? html`<span class="qp-fresh">${freshText(v)}</span>` : null}
    </header>
    <div class="qp-card-body">${body}</div>
  </article>`;
}

/** Plain card without a view binding. */
export function Panel({ title, children, testid }) {
  return html`<article class="qp-card" data-testid=${testid}><header><h2>${title}</h2></header>
    <div class="qp-card-body">${children}</div></article>`;
}
