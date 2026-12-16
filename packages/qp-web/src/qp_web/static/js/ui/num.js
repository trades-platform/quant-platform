import { html } from '../lib/preact.js';
import { fmtBp, fmtInt, fmtMoneyE4, fmtMs, fmtPriceE4, fmtShareE8, isNullish } from '../lib/decimal.js';

const FORMATTERS = Object.freeze({
  int: (v, o) => fmtInt(v, o),
  e4: (v, o) => fmtMoneyE4(v, o),
  price: (v, o) => fmtPriceE4(v, o),
  e8: (v, o) => fmtShareE8(v, o),
  bp: (v) => fmtBp(v),
  ms: (v) => fmtMs(v),
});

/** Right-aligned tabular number; data-raw keeps the exact wire string for copy and tests. */
export function Num({ v, kind = 'int', fracDigits, dir }) {
  const fmt = FORMATTERS[kind] ?? FORMATTERS.int;
  const nullish = isNullish(v);
  const cls = ['num', nullish ? 'num-null' : '', dir === 'up' ? 'up' : dir === 'down' ? 'down' : ''].filter(Boolean).join(' ');
  return html`<span class=${cls} data-raw=${nullish ? '' : v}>${fmt(v, { fracDigits })}</span>`;
}
