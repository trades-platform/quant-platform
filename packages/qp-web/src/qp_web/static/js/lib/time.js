// Time helpers. Microsecond timestamps arrive as decimal strings; converting to
// milliseconds keeps them far below 2^53, so the Number() here is exact.
import { EM_DASH, isNullish, toBig } from './decimal.js';

export const MARKET_TZ = 'Asia/Shanghai';
export const MARKET_TZ_LABEL = 'UTC+8';

/** Milliseconds since epoch (Number) from a microsecond decimal string. */
export function usToMs(us) {
  return Number(toBig(us) / 1000n);
}

/** Non-negative difference (ms, Number) between two microsecond strings. */
export function diffUsToMs(laterUs, earlierUs) {
  const d = (toBig(laterUs) - toBig(earlierUs)) / 1000n;
  return d < 0n ? 0 : Number(d);
}

const parts = new Intl.DateTimeFormat('en-CA', {
  timeZone: MARKET_TZ,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
});

function fields(ms) {
  const out = {};
  for (const p of parts.formatToParts(new Date(ms))) out[p.type] = p.value;
  return out;
}

/** "YYYY-MM-DD HH:mm:ss.mmm" in the market timezone; null -> em dash. */
export function fmtTsUs(us) {
  if (isNullish(us)) return EM_DASH;
  const big = toBig(us);
  const ms = Number(big / 1000n);
  const milli = String(((big / 1000n) % 1000n + 1000n) % 1000n).padStart(3, '0');
  const f = fields(ms);
  return `${f.year}-${f.month}-${f.day} ${f.hour}:${f.minute}:${f.second}.${milli}`;
}

/** Compact age: "0.8s", "12s", "3m 05s", "2h 01m". */
export function fmtAgeMs(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return EM_DASH;
  const v = Math.max(0, Math.floor(ms));
  if (v < 10_000) return `${(Math.floor(v / 100) / 10).toFixed(1)}s`;
  const s = Math.floor(v / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

/** Stopwatch "mm:ss" (hours roll into minutes). */
export function fmtStopwatchMs(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return EM_DASH;
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}
