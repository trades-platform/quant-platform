import { html } from '../lib/preact.js';
import { PLACEHOLDER_KINDS, STATUS_KINDS } from '../lib/status-kinds.js';

/** One of the six key states; `text` overrides the protocol word, `level="P0"` escalates UNKNOWN. */
export function StatusBadge({ kind, text, level, title }) {
  const def = STATUS_KINDS[kind] ?? STATUS_KINDS.UNOBSERVED;
  const st = STATUS_KINDS[kind] ? kind : 'UNOBSERVED';
  return html`<span class="qp-st" data-st=${st} data-level=${level} title=${title ?? def.hint}>
    <span class="qp-st-glyph" aria-hidden="true">${def.glyph}</span>
    <span>${text ?? def.label}</span>
  </span>`;
}

export function Placeholder({ kind, text }) {
  const label = PLACEHOLDER_KINDS[kind] ?? PLACEHOLDER_KINDS.NOT_LOADED;
  return html`<span class="qp-ph" data-ph=${PLACEHOLDER_KINDS[kind] ? kind : 'NOT_LOADED'}>${text ?? label}</span>`;
}
