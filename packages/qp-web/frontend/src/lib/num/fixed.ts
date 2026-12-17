import { isNullish, MINUS, toBig, type DecStr } from './dec';

export interface SplitFixed {
  readonly neg: boolean;
  readonly int: string;
  readonly frac: string;
}

/** Split a scaled integer string into sign, integer digits, and exactly `scale` fraction digits. */
export function splitFixed(s: DecStr | string, scale: number): SplitFixed {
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
export function fracDigitsUsed(s: DecStr | string, scale: number): number {
  const { frac } = splitFixed(s, scale);
  return frac.replace(/0+$/, '').length;
}

/** Column-adaptive fraction width: widest significant fraction in the column, at least `minFrac`. */
export function columnFracDigits(
  values: readonly (DecStr | string | null | undefined)[],
  scale: 4 | 6 | 8,
  minFrac = 0,
): number {
  let width = minFrac;
  for (const v of values) {
    if (isNullish(v)) continue;
    width = Math.max(width, fracDigitsUsed(v, scale));
  }
  return Math.min(width, scale);
}

/** Plain copyable value: ASCII minus, no grouping, full scale. */
export function rawFixed(s: DecStr | string | null | undefined, scale: number): string {
  if (isNullish(s)) return '';
  const { neg, int, frac } = splitFixed(s, scale);
  const body = scale > 0 ? `${int}.${frac}` : int;
  const out = neg ? `${MINUS}${body}` : body;
  return out.replace(MINUS, '-');
}
