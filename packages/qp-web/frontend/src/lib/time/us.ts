// Time helpers. Microsecond timestamps arrive as canonical decimal strings;
// converting to milliseconds keeps them far below 2^53 so Number() is exact.

import { asUs, EM_DASH, isDecStr, isNullish, toBig, type DecStr, type UsStr } from '../num/dec';

export const MARKET_TZ = 'Asia/Shanghai';
export const MARKET_TZ_LABEL = 'UTC+8';

/** Milliseconds since epoch (Number) from a microsecond decimal string. */
export function usToMs(us: UsStr | string): number {
  return Number(toBig(us) / 1000n);
}

/** Non-negative difference (ms, Number) between two microsecond decimal strings. */
export function diffUsToMs(laterUs: UsStr | string, earlierUs: UsStr | string): number {
  const d = (toBig(laterUs) - toBig(earlierUs)) / 1000n;
  return d < 0n ? 0 : Number(d);
}

const tsFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: MARKET_TZ,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
});

function formatParts(ms: number): Record<string, string> {
  const out: Record<string, string> = {};
  for (const p of tsFormatter.formatToParts(new Date(ms))) {
    out[p.type] = p.value;
  }
  return out;
}

/** "YYYY-MM-DD HH:mm:ss.mmm" in the market timezone (Asia/Shanghai); null -> em dash. */
export function fmtTsUs(us: UsStr | string | null | undefined): string {
  if (isNullish(us) || !isDecStr(us)) return EM_DASH;
  const big = toBig(us);
  const msBig = big / 1000n;
  const ms = Number(msBig);
  if (!Number.isFinite(ms)) return EM_DASH;
  const milli = String((((msBig % 1000n) + 1000n) % 1000n)).padStart(3, '0');
  const f = formatParts(ms);
  return `${f['year'] ?? '0000'}-${f['month'] ?? '00'}-${f['day'] ?? '00'} ${f['hour'] ?? '00'}:${f['minute'] ?? '00'}:${f['second'] ?? '00'}.${milli}`;
}

/** "HH:mm:ss" wall clock in the market timezone (Asia/Shanghai) for a microsecond timestamp; null -> null. */
export function marketHmsUs(us: UsStr | string | null | undefined): string | null {
  if (isNullish(us) || !isDecStr(us)) return null;
  const ms = Number(toBig(us) / 1000n);
  if (!Number.isFinite(ms)) return null;
  const f = formatParts(ms);
  return `${f['hour'] ?? '00'}:${f['minute'] ?? '00'}:${f['second'] ?? '00'}`;
}

/** Compact age: "0.8s", "12s", "3m 05s", "2h 01m". */
export function fmtAgeMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return EM_DASH;
  const v = Math.max(0, Math.floor(ms));
  if (v < 10_000) return `${(Math.floor(v / 100) / 10).toFixed(1)}s`;
  const s = Math.floor(v / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

/** Character width of the fixed top-bar age slot (matches `.qp-fresh-value { min-width: 7ch }`). */
export const AGE_SLOT_CH = 7;
const FIGURE_SPACE = '\u2007';

/**
 * `fmtAgeMs` left-padded with figure spaces (as wide as a digit under tabular/monospace figures) to exactly
 * `AGE_SLOT_CH` characters, so "9.9s" → "10s" → "1m 05s" → "2h 01m" never change the rendered width. Ages of
 * 100 hours or more would not fit and collapse to ">99h".
 */
export function fmtAgeMsSlot(ms: number | null | undefined): string {
  const text = fmtAgeMs(ms);
  return (text.length > AGE_SLOT_CH ? '>99h' : text).padStart(AGE_SLOT_CH, FIGURE_SPACE);
}

/** Stopwatch "mm:ss" (hours roll into minutes). */
export function fmtStopwatchMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return EM_DASH;
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}

/** Age given as a decimal-string millisecond count (view meta age_ms); null -> em dash. */
export function fmtAgeDec(ms: DecStr | string | null | undefined): string {
  if (isNullish(ms) || !isDecStr(ms)) return EM_DASH;
  return fmtAgeMs(Number(toBig(ms)));
}

/** Milliseconds between two microsecond decimal strings, for stopwatches; null when either is missing. */
export function ageMsBetween(
  laterUs: UsStr | string | null | undefined,
  earlierUs: UsStr | string | null | undefined,
): number | null {
  if (isNullish(laterUs) || isNullish(earlierUs) || !isDecStr(laterUs) || !isDecStr(earlierUs)) return null;
  return diffUsToMs(laterUs, earlierUs);
}

/** Wall-clock now in microseconds as a decimal string (for display only, never freshness). */
export function nowUsDec(): UsStr {
  return (BigInt(Date.now()) * 1000n).toString() as UsStr;
}

/** Parse an HTTP Retry-After integer-seconds header into milliseconds, or null if invalid. */
export function parseRetryAfterMs(raw: string | null | undefined, fallbackMs = 1000): number {
  if (raw === null || raw === undefined) return fallbackMs;
  const trimmed = raw.trim();
  if (!isDecStr(trimmed)) return fallbackMs;
  const sec = Number(toBig(trimmed));
  if (!Number.isFinite(sec) || sec < 0) return fallbackMs;
  return Math.min(sec * 1000, 60_000);
}

const MARKET_LOCAL = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/;
const MARKET_OFFSET_MS = 8 * 3_600_000;

/**
 * Market-local wall time (UTC+8, the `<input type="datetime-local">` format "YYYY-MM-DDTHH:mm[:ss]") to a
 * microsecond decimal string; anything else, or a date that does not exist, gives null.
 */
export function marketLocalToUs(value: string): UsStr | null {
  const m = MARKET_LOCAL.exec(value);
  if (!m) return null;
  const [y, mo, d, h, mi, s] = m.slice(1).map((x) => Number(x ?? '0')) as [number, number, number, number, number, number];
  const utc = Date.UTC(y, mo - 1, d, h, mi, s);
  const back = new Date(utc);
  if (back.getUTCFullYear() !== y || back.getUTCMonth() !== mo - 1 || back.getUTCDate() !== d || h > 23 || mi > 59 || s > 59) {
    return null;
  }
  return asUs(String(BigInt(utc - MARKET_OFFSET_MS) * 1000n));
}
