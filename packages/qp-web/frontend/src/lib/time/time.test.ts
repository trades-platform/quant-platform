import { describe, expect, it } from 'vitest';

import { EM_DASH } from '@/lib/num';
import {
  AGE_SLOT_CH,
  calendarSpanDays,
  dateInputToDay,
  isCalendarDay,
  ageMsBetween,
  diffUsToMs,
  fmtAgeDec,
  fmtAgeMs,
  fmtAgeMsSlot,
  fmtStopwatchMs,
  fmtTsUs,
  MonotonicClock,
  parseRetryAfterMs,
  usToMs,
} from './index';

describe('lib/time', () => {
  it('formats timestamps in Asia/Shanghai market timezone with exact milliseconds', () => {
    expect(fmtTsUs('1765872123456789')).toBe('2025-12-16 16:02:03.456');
    expect(fmtTsUs(null)).toBe(EM_DASH);
    expect(fmtTsUs(undefined)).toBe(EM_DASH);
    expect(usToMs('1765872123456789')).toBe(1765872123456);
    expect(diffUsToMs('2000', '1000')).toBe(1);
    expect(diffUsToMs('1000', '2000')).toBe(0);
    expect(ageMsBetween('5000000', '2000000')).toBe(3000);
    expect(ageMsBetween(null, '2000000')).toBeNull();
  });

  it('formats ages and stopwatches compactly', () => {
    expect(fmtAgeMs(812)).toBe('0.8s');
    expect(fmtAgeMs(12_000)).toBe('12s');
    expect(fmtAgeMs(185_000)).toBe('3m 05s');
    expect(fmtAgeMs(7_260_000)).toBe('2h 01m');
    expect(fmtAgeMs(null)).toBe(EM_DASH);
    expect(fmtAgeDec('812')).toBe('0.8s');
    expect(fmtAgeDec(null)).toBe(EM_DASH);
    expect(fmtStopwatchMs(65_400)).toBe('01:05');
    expect(fmtStopwatchMs(null)).toBe(EM_DASH);
    expect(parseRetryAfterMs('3')).toBe(3000);
    expect(parseRetryAfterMs('bad', 1500)).toBe(1500);
  });

  it('pads the top-bar age to a constant width so digit-length changes never shift the header', () => {
    const FIG = '\u2007';
    const samples = [null, 0, 812, 9_999, 10_000, 59_999, 60_000, 185_000, 3_599_999, 7_260_000, 359_999_999];
    for (const ms of samples) expect(fmtAgeMsSlot(ms)).toHaveLength(AGE_SLOT_CH);
    expect(fmtAgeMsSlot(9_900)).toBe(`${FIG.repeat(3)}9.9s`);
    expect(fmtAgeMsSlot(10_000)).toBe(`${FIG.repeat(4)}10s`);
    expect(fmtAgeMsSlot(65_000)).toBe(`${FIG}1m 05s`);
    expect(fmtAgeMsSlot(359_999_999)).toBe('99h 59m');
    // 100h+ would overflow the slot: it collapses instead of growing.
    expect(fmtAgeMsSlot(360_000_000)).toBe(`${FIG.repeat(3)}>99h`);
    expect(fmtAgeMsSlot(null)).toBe(`${FIG.repeat(6)}${EM_DASH}`);
  });

  it('MonotonicClock estimates webNowUs from server anchor + monotonic delta and fails closed on backwards clock', () => {
    let mono = 1000;
    const clk = new MonotonicClock(() => mono);
    expect(clk.estimatedUs()).toBeNull();
    clk.anchor('1000000000');
    expect(clk.estimatedUs()).toBe('1000000000');
    mono = 2500;
    expect(clk.estimatedUs()).toBe('1001500000');
    expect(clk.ageMsSince('1000500000')).toBe(1000);
    // Backwards monotonic clock fails closed
    mono = 500;
    expect(clk.estimatedUs()).toBeNull();
    expect(clk.ageMsSince('1000500000')).toBeNull();
  });
});

describe('lib/time calendar days', () => {
  it('accepts only real Gregorian YYYYMMDD days and counts inclusive spans', () => {
    expect(isCalendarDay('20240229')).toBe(true);
    expect(isCalendarDay('20260230')).toBe(false);
    expect(isCalendarDay('2026-12-01')).toBe(false);
    expect(calendarSpanDays('20261201', '20261201')).toBe(1);
    expect(calendarSpanDays('20251201', '20261201')).toBe(366);
    expect(calendarSpanDays('20261202', '20261201')).toBeNull();
    expect(calendarSpanDays('20261201', '20261340')).toBeNull();
    expect(dateInputToDay('2026-12-01')).toBe('20261201');
    expect(dateInputToDay('')).toBe('');
  });
});
