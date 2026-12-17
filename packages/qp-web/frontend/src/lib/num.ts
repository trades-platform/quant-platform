declare const DEC_BRAND: unique symbol;
declare const UNIT_BRAND: unique symbol;

export type DecStr = string & { readonly [DEC_BRAND]: true };
export type E4Str = DecStr & { readonly [UNIT_BRAND]: 'E4' };
export type E8Str = DecStr & { readonly [UNIT_BRAND]: 'E8' };
export type UsStr = DecStr & { readonly [UNIT_BRAND]: 'Us' };
export type VerStr = DecStr & { readonly [UNIT_BRAND]: 'Ver' };

export const EM_DASH = '\u2014';
export const MINUS = '\u2212';
const CANON_INT = /^-?(0|[1-9][0-9]*)$/;

export function isDecStr(v: unknown): v is DecStr {
  return typeof v === 'string' && CANON_INT.test(v) && v !== '-0';
}

export function asDec(v: unknown): DecStr | null {
  return isDecStr(v) ? v : null;
}

export function toBig(s: DecStr | string): bigint {
  if (!isDecStr(s)) throw new TypeError(`not canonical decimal string: ${String(s)}`);
  return BigInt(s);
}

export function cmpDec(a: DecStr | string, b: DecStr | string): -1 | 0 | 1 {
  const x = toBig(a);
  const y = toBig(b);
  return x < y ? -1 : x > y ? 1 : 0;
}

export function addDec(a: DecStr | string, b: DecStr | string): DecStr {
  return (toBig(a) + toBig(b)).toString() as DecStr;
}

export function sumDec(values: readonly (DecStr | string)[]): DecStr {
  let acc = 0n;
  for (const v of values) acc += toBig(v);
  return acc.toString() as DecStr;
}

export function prevDec(a: DecStr | string): DecStr {
  return (toBig(a) - 1n).toString() as DecStr;
}

function groupDigits(digits: string): string {
  let out = '';
  for (let i = 0; i < digits.length; i += 1) {
    if (i > 0 && (digits.length - i) % 3 === 0) out += ',';
    out += digits[i];
  }
  return out;
}

function splitFixed(s: string, scale: number): { neg: boolean; intPart: string; frac: string } {
  toBig(s);
  const neg = s.startsWith('-');
  const digits = neg ? s.slice(1) : s;
  const padded = digits.padStart(scale + 1, '0');
  return {
    neg,
    intPart: padded.slice(0, padded.length - scale),
    frac: scale > 0 ? padded.slice(padded.length - scale) : '',
  };
}

export function fmtFixed(
  v: DecStr | string | null | undefined,
  scale: 0 | 4 | 8,
  opts: { minFrac?: number; group?: boolean; signed?: boolean } = {},
): string {
  if (v === null || v === undefined) return EM_DASH;
  const { minFrac = 0, group = true, signed = false } = opts;
  const { neg, intPart, frac } = splitFixed(v, scale);
  const sig = frac.replace(/0+$/, '').length;
  const width = Math.min(scale, Math.max(minFrac, sig));
  const head = group ? groupDigits(intPart) : intPart;
  const body = width > 0 ? `${head}.${frac.slice(0, width)}` : head;
  const isZero = /^0*$/.test(intPart + frac);
  if (neg) return `${MINUS}${body}`;
  if (signed && !isZero) return `+${body}`;
  return body;
}

export function fmtInt(v: DecStr | string | null | undefined, signed = false): string {
  return fmtFixed(v, 0, { signed });
}

export function fmtMoneyE4(v: E4Str | string | null | undefined, signed = false): string {
  return fmtFixed(v, 4, { minFrac: 2, signed });
}

export function fmtTsUs(us: UsStr | string | null | undefined): string {
  if (us === null || us === undefined || !isDecStr(us)) return EM_DASH;
  const msBig = toBig(us) / 1000n;
  const ms = Number(msBig);
  if (!Number.isFinite(ms)) return EM_DASH;
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  const fff = String(d.getMilliseconds()).padStart(3, '0');
  return `${hh}:${mm}:${ss}.${fff}`;
}

export function fmtAgeMs(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return EM_DASH;
  const clamped = Math.max(0, Math.floor(ms));
  if (clamped < 1000) return `${clamped} ms`;
  return `${(clamped / 1000).toFixed(1)} s`;
}

export function fmtStopwatchMs(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return EM_DASH;
  const sec = Math.max(0, Math.floor(ms / 1000));
  const m = String(Math.floor(sec / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${m}:${s}`;
}

export function ageMsBetween(nowUs: UsStr | string | null, thenUs: UsStr | string | null): number | null {
  if (!isDecStr(nowUs) || !isDecStr(thenUs)) return null;
  const diffMs = (toBig(nowUs) - toBig(thenUs)) / 1000n;
  return Number(diffMs < 0n ? 0n : diffMs);
}
