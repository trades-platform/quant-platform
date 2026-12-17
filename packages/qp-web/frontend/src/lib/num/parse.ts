import { INT64_MAX, INT64_MIN, toBig, type DecStr } from './dec';

export type ParseFixedErr = 'FORMAT' | 'PRECISION' | 'RANGE';
export type ParseFixedDetail =
  | 'EMPTY'
  | 'SYNTAX'
  | 'TOO_MANY_DECIMALS'
  | 'OUT_OF_RANGE'
  | 'BELOW_MIN'
  | 'ABOVE_MAX';

export type ParseFixedResult =
  | { readonly ok: true; readonly v: DecStr }
  | { readonly ok: false; readonly err: ParseFixedErr; readonly detail: ParseFixedDetail };

export interface ParseFixedOptions {
  readonly min?: DecStr | string;
  readonly max?: DecStr | string;
}

const GROUPED = /^-?[0-9]{1,3}(,[0-9]{3})*(\.[0-9]*)?$/;
const PLAIN = /^-?[0-9]+(\.[0-9]*)?$/;

/**
 * Parse human input into a scaled canonical integer string.
 * Rejects exponents, '+', full-width digits, misplaced grouping, and excess fraction digits (no rounding).
 */
export function parseFixed(
  text: unknown,
  scale: 0 | 4 | 6 | 8,
  opts: ParseFixedOptions = {},
): ParseFixedResult {
  const min = opts.min ?? INT64_MIN.toString();
  const max = opts.max ?? INT64_MAX.toString();
  if (typeof text !== 'string') return { ok: false, err: 'FORMAT', detail: 'SYNTAX' };
  const t = text.trim();
  if (t === '') return { ok: false, err: 'FORMAT', detail: 'EMPTY' };
  if (!(PLAIN.test(t) || GROUPED.test(t))) return { ok: false, err: 'FORMAT', detail: 'SYNTAX' };
  const neg = t.startsWith('-');
  const unsigned = (neg ? t.slice(1) : t).replaceAll(',', '');
  const parts = unsigned.split('.');
  const intDigits = parts[0] ?? '';
  const fracDigits = parts[1] ?? '';
  if (intDigits === '' && fracDigits === '') return { ok: false, err: 'FORMAT', detail: 'SYNTAX' };
  if (fracDigits.length > scale) return { ok: false, err: 'PRECISION', detail: 'TOO_MANY_DECIMALS' };
  const scaled = BigInt((intDigits || '0') + fracDigits.padEnd(scale, '0'));
  const value = neg ? -scaled : scaled;
  if (value < INT64_MIN || value > INT64_MAX) return { ok: false, err: 'RANGE', detail: 'OUT_OF_RANGE' };
  if (value < toBig(min)) return { ok: false, err: 'RANGE', detail: 'BELOW_MIN' };
  if (value > toBig(max)) return { ok: false, err: 'RANGE', detail: 'ABOVE_MAX' };
  return { ok: true, v: value.toString() as DecStr };
}

export function parseIntStr(text: unknown, opts: ParseFixedOptions = {}): ParseFixedResult {
  return parseFixed(text, 0, opts);
}
