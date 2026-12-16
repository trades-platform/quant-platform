import { html } from '../lib/preact.js';

/**
 * Dense table: cols = [{key, label, num?, render?(row)}]. An empty list is a real fact ("无"); a stale empty list
 * says "最近已知为空" so it is never read as "currently empty".
 */
export function Grid({ cols, rows, stale = false, rowKey, testid }) {
  if (!rows || rows.length === 0) {
    return html`<p class="qp-empty" data-testid=${testid}>${stale ? '最近已知为空' : '无'}</p>`;
  }
  return html`<div class="qp-scroll"><table class="qp-grid" data-testid=${testid}>
    <thead><tr>${cols.map((c) => html`<th scope="col" class=${c.num ? 'num' : ''}>${c.label}</th>`)}</tr></thead>
    <tbody>${rows.map(
      (r, i) => html`<tr key=${rowKey ? rowKey(r) : i}>${cols.map(
        (c) => html`<td class=${c.num ? 'num' : ''}>${c.render ? c.render(r) : r[c.key] ?? '—'}</td>`,
      )}</tr>`,
    )}</tbody>
  </table></div>`;
}

export function KV({ rows }) {
  return html`<dl class="qp-kv">${rows.map(([k, v]) => html`<dt>${k}</dt><dd>${v ?? '—'}</dd>`)}</dl>`;
}
