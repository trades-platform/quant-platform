// Lossless decimal-string integers (every integer on the qp-web wire is a
// canonical decimal string). This module and lib/time.js are the only places
// allowed to call BigInt(); formatting never rounds and never goes through a
// JS double.

export const EM_DASH = '\u2014';
export const MINUS = '\u2212';
export const INT64_MIN = -(2n ** 63n);
export const INT64_MAX = 2n ** 63n - 1n;

const CANON_INT = /^-?(0|[1-9][0-9]*)$/;

/** True for a canonical decimal integer string ("0", "-12", never "-0", "01", "+1"). */
export function isDecStr(s) {
  return typeof s === 'string' && CANON_INT.test(s) && s !== '-0';
}

export function toBig(s) {
  if (!isDecStr(s)) throw new TypeError(`not a canonical decimal string: ${String(s)}`);
  return BigInt(s);
}

export function cmpDec(a, b) {
  const x = toBig(a);
  const y = toBig(b);
  return x < y ? -1 : x > y ? 1 : 0;
}

export function addDec(a, b) {
  return (toBig(a) + toBig(b)).toString();
}

export function sumDec(values) {
  let acc = 0n;
  for (const v of values) acc += toBig(v);
  return acc.toString();
}

export function isNullish(v) {
  return v === null || v === undefined;
}

function groupDigits(digits) {
  let out = '';
  for (let i = 0; i < digits.length; i += 1) {
    if (i > 0 && (digits.length - i) % 3 === 0) out += ',';
    out += digits[i];
  }
  return out;
}

/** Split a scaled integer string into sign, integer digits and exactly `scale` fraction digits. */
export function splitFixed(s, scale) {
  toBig(s);
  const neg = s.startsWith('-');
  const digits = neg ? s.slice(1) : s;
  const padded = digits.padStart(scale + 1, '0');
  return {
    neg,
    int: padded.slice(0, padded.length - scale),
    frac: scale > 0 ? padded.slice(padded.length - scale) : '',
  };
}

/** Number of significant fraction digits (trailing zeros dropped). */
export function fracDigitsUsed(s, scale) {
  const { frac } = splitFixed(s, scale);
  return frac.replace(/0+$/, '').length;
}

/** Column-adaptive fraction width: the widest significant fraction in the column, at least `minFrac`. */
export function columnFracDigits(values, scale, minFrac = 0) {
  let width = minFrac;
  for (const v of values) {
    if (isNullish(v)) continue;
    width = Math.max(width, fracDigitsUsed(v, scale));
  }
  return Math.min(width, scale);
}

/**
 * Format a scaled integer string. Never rounds: the shown fraction width is
 * max(fracDigits ?? minFrac, significant digits). null/undefined -> em dash.
 */
export function fmtFixed(s, scale, opts = {}) {
  if (isNullish(s)) return EM_DASH;
  const { minFrac = 0, fracDigits, group = true, signed = false } = opts;
  const { neg, int, frac } = splitFixed(s, scale);
  const width = Math.min(scale, Math.max(fracDigits ?? minFrac, fracDigitsUsed(s, scale)));
  const intPart = group ? groupDigits(int) : int;
  const body = width > 0 ? `${intPart}.${frac.slice(0, width)}` : intPart;
  const isZero = /^0*$/.test(int + frac);
  if (neg) return `${MINUS}${body}`;
  if (signed && !isZero) return `+${body}`;
  return body;
}

export function fmtInt(s, opts = {}) {
  return fmtFixed(s, 0, opts);
}

/** Money/cash/PnL `_e4`: at least 2 fraction digits, all significant digits shown. */
export function fmtMoneyE4(s, opts = {}) {
  return fmtFixed(s, 4, { minFrac: 2, ...opts });
}

/** Price/cost `_e4`: at least 2 fraction digits (0.01 stock tick, 0.001 ETF tick appear naturally). */
export function fmtPriceE4(s, opts = {}) {
  return fmtFixed(s, 4, { minFrac: 2, ...opts });
}

/** Share `_e8` (1e8 == 100%) as a percentage. */
export function fmtShareE8(s, opts = {}) {
  if (isNullish(s)) return EM_DASH;
  return `${fmtFixed(s, 6, { minFrac: 0, ...opts })}%`;
}

export function fmtBp(s) {
  if (isNullish(s)) return EM_DASH;
  return `${fmtInt(s)} bp`;
}

/** Milliseconds: "350 ms" below one second, otherwise exact seconds ("1.234 s"). */
export function fmtMs(s) {
  if (isNullish(s)) return EM_DASH;
  const v = toBig(s);
  const abs = v < 0n ? -v : v;
  if (abs < 1000n) return `${fmtInt(s)} ms`;
  return `${fmtFixed(s, 3, { minFrac: 1 })} s`;
}

/** Plain copyable value: ASCII minus, no grouping, full scale. */
export function rawFixed(s, scale) {
  if (isNullish(s)) return '';
  return fmtFixed(s, scale, { fracDigits: scale, group: false }).replace(MINUS, '-');
}

const GROUPED = /^-?[0-9]{1,3}(,[0-9]{3})*(\.[0-9]*)?$/;
const PLAIN = /^-?[0-9]+(\.[0-9]*)?$/;

/**
 * Parse human input into a scaled integer string. Rejects exponents, '+',
 * full-width digits, misplaced grouping and excess fraction digits (no rounding).
 * Returns {ok: true, value} or {ok: false, error}.
 */
export function parseFixed(text, scale, opts = {}) {
  const { min = INT64_MIN.toString(), max = INT64_MAX.toString() } = opts;
  if (typeof text !== 'string') return { ok: false, error: 'SYNTAX' };
  const t = text.trim();
  if (t === '') return { ok: false, error: 'EMPTY' };
  if (!(PLAIN.test(t) || GROUPED.test(t))) return { ok: false, error: 'SYNTAX' };
  const neg = t.startsWith('-');
  const unsigned = (neg ? t.slice(1) : t).replaceAll(',', '');
  const [intDigits, fracDigits = ''] = unsigned.split('.');
  if (intDigits === '' && fracDigits === '') return { ok: false, error: 'SYNTAX' };
  if (fracDigits.length > scale) return { ok: false, error: 'TOO_MANY_DECIMALS' };
  const scaled = BigInt((intDigits || '0') + fracDigits.padEnd(scale, '0'));
  const value = neg ? -scaled : scaled;
  if (value < INT64_MIN || value > INT64_MAX) return { ok: false, error: 'OUT_OF_RANGE' };
  if (value < toBig(min)) return { ok: false, error: 'BELOW_MIN' };
  if (value > toBig(max)) return { ok: false, error: 'ABOVE_MAX' };
  return { ok: true, value: value.toString() };
}

export function parseIntStr(text, opts = {}) {
  return parseFixed(text, 0, opts);
}

export function prevDec(s) {
  return (toBig(s) - 1n).toString();
}
