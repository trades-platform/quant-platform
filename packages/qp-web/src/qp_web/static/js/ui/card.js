import { html } from '../lib/preact.js';

export function Card({ title, stale = false, fresh, children, testid }) {
  return html`<article class=${stale ? 'qp-card is-stale' : 'qp-card'} data-stale=${stale ? 'true' : 'false'} data-testid=${testid}>
    <header><h2>${title}</h2>${fresh ? html`<span class="qp-fresh">${fresh}</span>` : null}</header>
    <div class="qp-card-body">${children}</div>
  </article>`;
}
