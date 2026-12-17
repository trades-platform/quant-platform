import { EM_DASH, isNullish, MINUS, toBig, type DecStr, type E4Str, type E8Str } from './dec';
import { fracDigitsUsed, splitFixed } from './fixed';

export interface FmtFixedOptions {
  readonly frac?: number | undefined;
  readonly fracDigits?: number | undefined;
  readonly minFrac?: number | undefined;
  readonly group?: boolean | undefined;
  readonly sign?: boolean | undefined;
  readonly signed?: boolean | undefined;
}

function groupDigits(digits: string): string {
  let out = '';
  for (let i = 0; i < digits.length; i += 1) {
    if (i > 0 && (digits.length - i) % 3 === 0) out += ',';
    out += digits[i] ?? '';
  }
  return out;
}

/**
 * Format a scaled integer string without rounding.
 * Shown fraction width is max(frac ?? fracDigits ?? minFrac, significant digits).
 * null/undefined -> em dash; negative sign -> U+2212.
 */
export function fmtFixed(
  v: DecStr | string | null | undefined,
  scale: 0 | 3 | 4 | 6 | 8,
  opts: FmtFixedOptions = {},
): string {
  if (isNullish(v)) return EM_DASH;
  const minWidth = opts.frac ?? opts.fracDigits ?? opts.minFrac ?? 0;
  const group = opts.group ?? true;
  const showPlus = opts.sign ?? opts.signed ?? false;
  const { neg, int, frac } = splitFixed(v, scale);
  const width = Math.min(scale, Math.max(minWidth, fracDigitsUsed(v, scale)));
  const intPart = group ? groupDigits(int) : int;
  const body = width > 0 ? `${intPart}.${frac.slice(0, width)}` : intPart;
  const isZero = /^0*$/.test(int + frac);
  if (neg) return `${MINUS}${body}`;
  if (showPlus && !isZero) return `+${body}`;
  return body;
}

export function fmtInt(v: DecStr | string | null | undefined, opts: FmtFixedOptions = {}): string {
  return fmtFixed(v, 0, opts);
}

/** Money/cash/PnL `_e4`: at least 2 fraction digits, all significant digits shown. */
export function fmtMoneyE4(v: E4Str | string | null | undefined, opts: FmtFixedOptions = {}): string {
  return fmtFixed(v, 4, { minFrac: 2, ...opts });
}

/** Price/cost `_e4`: at least 2 fraction digits (0.01 stock tick, 0.001 ETF tick appear naturally). */
export function fmtPriceE4(v: E4Str | string | null | undefined, opts: FmtFixedOptions = {}): string {
  return fmtFixed(v, 4, { minFrac: 2, ...opts });
}

/** Share `_e8` (1e8 == 100%) formatted as a percentage. */
export function fmtShareE8(v: E8Str | string | null | undefined, opts: FmtFixedOptions = {}): string {
  if (isNullish(v)) return EM_DASH;
  return `${fmtFixed(v, 6, { minFrac: 0, ...opts })}%`;
}

export function fmtBp(v: DecStr | string | null | undefined): string {
  if (isNullish(v)) return EM_DASH;
  return `${fmtInt(v)} bp`;
}

/** Milliseconds: "350 ms" below one second, otherwise exact seconds ("1.234 s"). */
export function fmtMs(v: DecStr | string | null | undefined): string {
  if (isNullish(v)) return EM_DASH;
  const n = toBig(v);
  const abs = n < 0n ? -n : n;
  if (abs < 1000n) return `${fmtInt(v)} ms`;
  return `${fmtFixed(v, 3, { minFrac: 1 })} s`;
}
