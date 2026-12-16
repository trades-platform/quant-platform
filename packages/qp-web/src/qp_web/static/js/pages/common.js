import { html } from '../lib/preact.js';
import { Card } from '../ui/card.js';
import { Placeholder } from '../ui/status.js';

/** A card whose view is not loaded yet: it renders as stale with an explicit placeholder, never as empty data. */
export function PendingCard({ title, view }) {
  return html`<${Card} title=${title} stale=${true} testid=${`card-${view}`}>
    <p><${Placeholder} kind="NOT_LOADED" /> <span class="qp-ident">${view}</span></p>
  </${Card}>`;
}

export function Page({ title, children }) {
  return html`<section>
    <h1>${title}</h1>
    ${children}
  </section>`;
}
