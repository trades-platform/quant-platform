// Calendar days as `YYYYMMDD` (qp TradingDay strings). Pure calendar arithmetic: no trading calendar here.

const DAY_RE = /^([0-9]{4})([0-9]{2})([0-9]{2})$/;
const MS_PER_DAY = 86_400_000;

function dayUtcMs(day: string): number | null {
  const m = DAY_RE.exec(day);
  if (m === null) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  const ms = Date.UTC(y, mo - 1, d);
  const back = new Date(ms);
  return back.getUTCFullYear() === y && back.getUTCMonth() === mo - 1 && back.getUTCDate() === d ? ms : null;
}

/** True for a real Gregorian date written as `YYYYMMDD` (20260230 is not). */
export function isCalendarDay(day: string): boolean {
  return dayUtcMs(day) !== null;
}

/** Inclusive number of calendar days in `[start, end]`; null when either end is not a calendar day or start > end. */
export function calendarSpanDays(start: string, end: string): number | null {
  const a = dayUtcMs(start);
  const b = dayUtcMs(end);
  if (a === null || b === null || a > b) return null;
  return Math.round((b - a) / MS_PER_DAY) + 1;
}

/** `YYYY-MM-DD` (an `<input type="date">` value) -> `YYYYMMDD`; anything else -> ''. */
export function dateInputToDay(value: string): string {
  return /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value) ? value.replaceAll('-', '') : '';
}

/** A non-negative microsecond duration (decimal string) as `N s` / `N.NNN s` / `N ms`; anything else -> '—'. */
export function fmtDurationUs(us: string | null | undefined): string {
  if (typeof us !== 'string' || !/^(0|[1-9][0-9]*)$/.test(us)) return '—';
  const v = BigInt(us);
  if (v % 1_000_000n === 0n) return `${v / 1_000_000n} s`;
  if (v % 1_000n === 0n && v < 1_000_000n) return `${v / 1_000n} ms`;
  const ms = v / 1_000n;
  return `${ms / 1_000n}.${(ms % 1_000n).toString().padStart(3, '0')} s`;
}
