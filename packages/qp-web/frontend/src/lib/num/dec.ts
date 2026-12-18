// Lossless decimal-string integers (every integer on the qp-web wire is a canonical decimal string).
// Formatting and comparisons never round and never pass through JS IEEE-754 doubles.

declare const BRAND: unique symbol;
type Brand<T, K extends string> = T & { readonly [BRAND]: K };

export type DecStr = Brand<string, 'Dec'>;
export type E4Str = Brand<DecStr, 'E4'>;
export type E8Str = Brand<DecStr, 'E8'>;
export type UsStr = Brand<DecStr, 'Us'>;
export type VerStr = Brand<DecStr, 'Ver'>;

export const EM_DASH = '\u2014';
export const MINUS = '\u2212';
export const INT64_MIN = -(2n ** 63n);
export const INT64_MAX = 2n ** 63n - 1n;

const CANON_INT = /^-?(0|[1-9][0-9]*)$/;

export function isNullish(v: unknown): v is null | undefined {
  return v === null || v === undefined;
}

/** True for a canonical decimal integer string ("0", "-12", never "-0", "01", "+1"). */
export function isDecStr(v: unknown): v is DecStr {
  return typeof v === 'string' && CANON_INT.test(v) && v !== '-0';
}

export function asDec(v: unknown): DecStr | null {
  return isDecStr(v) ? v : null;
}

export function asE4(v: unknown): E4Str | null {
  return isDecStr(v) ? (v as E4Str) : null;
}

export function asE8(v: unknown): E8Str | null {
  return isDecStr(v) ? (v as E8Str) : null;
}

export function asUs(v: unknown): UsStr | null {
  return isDecStr(v) ? (v as UsStr) : null;
}

export function asVer(v: unknown): VerStr | null {
  return isDecStr(v) ? (v as VerStr) : null;
}

export function toBig(s: DecStr | string): bigint {
  if (!isDecStr(s)) throw new TypeError(`not a canonical decimal string: ${String(s)}`);
  return BigInt(s);
}

/**
 * Exact BigInt comparison. `null` / `undefined` are accepted and always order after every value (two of them are
 * equal), so `cmpDec` is safe as an Array#sort comparator over nullable wire fields. Any other non-canonical string
 * still throws a TypeError: a malformed wire value is a bug, never silently reordered.
 */
export function cmpDec(
  a: DecStr | string | null | undefined,
  b: DecStr | string | null | undefined,
): -1 | 0 | 1 {
  if (isNullish(a) || isNullish(b)) {
    if (isNullish(a) && isNullish(b)) return 0;
    return isNullish(a) ? 1 : -1;
  }
  const x = toBig(a);
  const y = toBig(b);
  return x < y ? -1 : x > y ? 1 : 0;
}

export function addDec(a: DecStr | string, b: DecStr | string): DecStr {
  return (toBig(a) + toBig(b)).toString() as DecStr;
}

export function incDec(a: DecStr | string): DecStr {
  return (toBig(a) + 1n).toString() as DecStr;
}

/** `a - 1` exactly; a missing value (`null` / `undefined`) has no predecessor and yields `null`. */
export function prevDec(a: DecStr | string): DecStr;
export function prevDec(a: DecStr | string | null | undefined): DecStr | null;
export function prevDec(a: DecStr | string | null | undefined): DecStr | null {
  if (isNullish(a)) return null;
  return (toBig(a) - 1n).toString() as DecStr;
}

export function sumDec(values: readonly (DecStr | string)[]): DecStr {
  let acc = 0n;
  for (const v of values) acc += toBig(v);
  return acc.toString() as DecStr;
}
