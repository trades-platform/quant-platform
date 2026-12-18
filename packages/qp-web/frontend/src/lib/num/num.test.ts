import type { Row } from '@tanstack/react-table';
import { describe, expect, it } from 'vitest';

import {
  addDec,
  asDec,
  asE4,
  asE8,
  asUs,
  asVer,
  cmpDec,
  cmpDecNullable,
  columnFracDigits,
  decSortingFn,
  decSortingFnNullsLast,
  EM_DASH,
  fmtBp,
  fmtInt,
  fmtMoneyE4,
  fmtMs,
  fmtPriceE4,
  fmtShareE8,
  incDec,
  isDecStr,
  MINUS,
  parseFixed,
  parseIntStr,
  prevDec,
  rawFixed,
  sumDec,
  toBig,
  withDecNullsLast,
} from './index';

describe('lib/num', () => {
  it('accepts canonical decimal strings only', () => {
    for (const s of ['0', '7', '-12', '9223372036854775807', '-9223372036854775808']) {
      expect(isDecStr(s)).toBe(true);
      expect(asDec(s)).toBe(s);
      expect(asE4(s)).toBe(s);
      expect(asE8(s)).toBe(s);
      expect(asUs(s)).toBe(s);
      expect(asVer(s)).toBe(s);
    }
    for (const bad of ['-0', '01', '+1', '1.0', '1e3', ' 1', '', '١', 7, null, undefined, '0x10']) {
      expect(isDecStr(bad)).toBe(false);
      expect(asDec(bad)).toBeNull();
    }
    expect(() => toBig('1.5')).toThrow(TypeError);
  });

  it('preserves values beyond 2^53 exactly', () => {
    const big = '9007199254740993';
    expect(fmtInt(big)).toBe('9,007,199,254,740,993');
    expect(cmpDec(big, '9007199254740992')).toBe(1);
    expect(addDec(big, '1')).toBe('9007199254740994');
    expect(incDec(big)).toBe('9007199254740994');
    expect(prevDec(big)).toBe('9007199254740992');
    expect(sumDec(['60000000', '40000000'])).toBe('100000000');
    expect(rawFixed('9223372036854775807', 4)).toBe('922337203685477.5807');
  });

  it('renders null/undefined as em dash and zero as zero', () => {
    expect(fmtMoneyE4(null)).toBe(EM_DASH);
    expect(fmtMoneyE4(undefined)).toBe(EM_DASH);
    expect(fmtMoneyE4('0')).toBe('0.00');
    expect(fmtInt('0')).toBe('0');
    expect(fmtBp(null)).toBe(EM_DASH);
    expect(fmtMs(null)).toBe(EM_DASH);
    expect(rawFixed(null, 4)).toBe('');
  });

  it('formats _e4 money without rounding and uses U+2212 minus', () => {
    expect(fmtMoneyE4('12345678900')).toBe('1,234,567.89');
    expect(fmtMoneyE4('12345678912')).toBe('1,234,567.8912');
    expect(fmtMoneyE4('12345678910')).toBe('1,234,567.891');
    expect(fmtMoneyE4('1')).toBe('0.0001');
    expect(fmtMoneyE4('-5')).toBe(`${MINUS}0.0005`);
    expect(fmtMoneyE4('-12300')).toBe(`${MINUS}1.23`);
    expect(fmtMoneyE4('12300', { signed: true })).toBe('+1.23');
    expect(fmtMoneyE4('12300', { sign: true })).toBe('+1.23');
    expect(fmtMoneyE4('0', { signed: true })).toBe('0.00');
  });

  it('computes column-adaptive fraction width', () => {
    const col = ['12345678900', '10000', null, '12345678912'];
    const w = columnFracDigits(col, 4, 2);
    expect(w).toBe(4);
    expect(col.map((v) => fmtMoneyE4(v, { frac: w }))).toEqual([
      '1,234,567.8900',
      '1.0000',
      EM_DASH,
      '1,234,567.8912',
    ]);
    expect(columnFracDigits(['10000', '20000'], 4, 2)).toBe(2);
    expect(fmtPriceE4('123400', { fracDigits: 1 })).toBe('12.34');
  });

  it('formats _e8 share, _bp, and _ms', () => {
    expect(fmtShareE8('100000000')).toBe('100%');
    expect(fmtShareE8('60000000')).toBe('60%');
    expect(fmtShareE8('33333333')).toBe('33.333333%');
    expect(fmtShareE8('1')).toBe('0.000001%');
    expect(fmtBp('150')).toBe('150 bp');
    expect(fmtMs('350')).toBe('350 ms');
    expect(fmtMs('1200')).toBe('1.2 s');
    expect(fmtMs('61234')).toBe('61.234 s');
    expect(fmtMs('-999')).toBe(`${MINUS}999 ms`);
  });

  it('parses fixed input strictly with exact scaling and error categories', () => {
    expect(parseFixed('123.45', 4)).toEqual({ ok: true, v: '1234500' });
    expect(parseFixed('1,234,567.8912', 4)).toEqual({ ok: true, v: '12345678912' });
    expect(parseFixed('  7 ', 4)).toEqual({ ok: true, v: '70000' });
    expect(parseFixed('-0.00', 4)).toEqual({ ok: true, v: '0' });
    expect(parseFixed('-1.5', 4)).toEqual({ ok: true, v: '-15000' });
    expect(parseFixed('1.', 4)).toEqual({ ok: true, v: '10000' });
    expect(parseFixed('922337203685477.5807', 4)).toEqual({ ok: true, v: '9223372036854775807' });
    expect(parseFixed('60', 6)).toEqual({ ok: true, v: '60000000' });
    expect(parseFixed('9007199254740993', 0)).toEqual({ ok: true, v: '9007199254740993' });
    expect(parseIntStr('42')).toEqual({ ok: true, v: '42' });

    expect(parseFixed('', 4)).toEqual({ ok: false, err: 'FORMAT', detail: 'EMPTY' });
    expect(parseFixed('1.23456', 4)).toEqual({ ok: false, err: 'PRECISION', detail: 'TOO_MANY_DECIMALS' });
    for (const bad of ['1e3', '+1', '１２', '1,23', '.5', '-']) {
      expect(parseFixed(bad, 4)).toEqual({ ok: false, err: 'FORMAT', detail: 'SYNTAX' });
    }
    expect(parseFixed('12,3456', 0)).toEqual({ ok: false, err: 'FORMAT', detail: 'SYNTAX' });
    expect(parseFixed(42, 0)).toEqual({ ok: false, err: 'FORMAT', detail: 'SYNTAX' });
    expect(parseFixed('922337203685477.5808', 4)).toEqual({ ok: false, err: 'RANGE', detail: 'OUT_OF_RANGE' });
    expect(parseFixed('0', 0, { min: '1' })).toEqual({ ok: false, err: 'RANGE', detail: 'BELOW_MIN' });
    expect(parseFixed('101', 0, { max: '100' })).toEqual({ ok: false, err: 'RANGE', detail: 'ABOVE_MAX' });
  });

  it('round-trips rawFixed -> parseFixed across extreme values', () => {
    for (const s of ['0', '1', '-1', '12345678912', '9007199254740993', '-9223372036854775808']) {
      expect(parseFixed(rawFixed(s, 4), 4)).toEqual({ ok: true, v: s });
    }
  });

  it('decSortingFn sorts BigInt values accurately and sinks nullish to bottom', () => {
    const mkRow = (val: string | null | undefined) =>
      ({ getValue: () => val }) as unknown as Row<{ v: string | null | undefined }>;
    const values = [null, '9007199254740993', '-5', undefined, '9007199254740992', '0'];
    const rows = values.map(mkRow);
    rows.sort((a, b) => decSortingFn(a, b, 'v'));
    expect(rows.map((r) => r.getValue('v'))).toEqual([
      '-5',
      '0',
      '9007199254740992',
      '9007199254740993',
      null,
      undefined,
    ]);
    expect(cmpDecNullable(null, undefined)).toBe(0);
    expect(cmpDecNullable(null, '0')).toBe(1);
    expect(cmpDecNullable('0', null)).toBe(-1);
  });

  it('cmpDec and prevDec handle null/undefined safely; malformed strings still throw', () => {
    expect(cmpDec(null, '0')).toBe(1);
    expect(cmpDec('0', undefined)).toBe(-1);
    expect(cmpDec(null, undefined)).toBe(0);
    const sorted = ['3', null, '-9007199254740993', undefined, '0'].sort(cmpDec);
    expect(sorted.slice(0, 3)).toEqual(['-9007199254740993', '0', '3']);
    expect(sorted.slice(3).every((v) => v === null || v === undefined)).toBe(true);
    expect(() => cmpDec('1.5', '1')).toThrow(TypeError);
    expect(prevDec(null)).toBeNull();
    expect(prevDec(undefined)).toBeNull();
    expect(prevDec('9007199254740993')).toBe('9007199254740992');
    expect(() => prevDec('x')).toThrow(TypeError);
  });

  it('decSortingFnNullsLast keeps nulls last in both directions once TanStack negates descending results', () => {
    const mkRow = (val: string | null) => ({ getValue: () => val }) as unknown as Row<{ v: string | null }>;
    const values = ['2', null, '9007199254740993', 'bad', '-1'];
    const order = (desc: boolean) => {
      const fn = decSortingFnNullsLast<{ v: string | null }>(desc);
      // TanStack's getSortedRowModel: a descending column multiplies the sorting function's result by -1.
      const rows = values.map(mkRow).sort((a, b) => (desc ? -1 : 1) * fn(a, b, 'v'));
      return rows.map((r) => r.getValue('v'));
    };
    expect(order(false).slice(0, 3)).toEqual(['-1', '2', '9007199254740993']);
    expect(order(false).slice(3)).toEqual(expect.arrayContaining([null, 'bad']));
    expect(order(true).slice(0, 3)).toEqual(['9007199254740993', '2', '-1']);
    expect(order(true).slice(3)).toEqual(expect.arrayContaining([null, 'bad']));
  });

  it('withDecNullsLast rewrites only decSortingFn columns (grouped ones too) using the sorted direction', () => {
    const plain = { accessorKey: 'name', header: 'n' };
    const dec = { accessorKey: 'a.b', header: 'v', sortingFn: decSortingFn<{ name: string }> };
    const group = { header: 'g', columns: [{ id: 'q', header: 'q', sortingFn: decSortingFn<{ name: string }> }] };
    const out = withDecNullsLast<{ name: string }>([plain, dec, group], [{ id: 'a_b', desc: true }]);
    expect(out[0]).toBe(plain);
    expect(out[1]?.sortingFn).not.toBe(decSortingFn);
    const mkRow = (val: string | null) => ({ getValue: () => val }) as unknown as Row<{ name: string }>;
    const fn = out[1]?.sortingFn as (a: Row<{ name: string }>, b: Row<{ name: string }>, id: string) => number;
    // Descending: a null is pre-inverted (-1) so TanStack's negation sends it to the bottom.
    expect(fn(mkRow(null), mkRow('1'), 'a_b')).toBe(-1);
    const inner = (out[2] as { columns: { sortingFn: unknown }[] }).columns[0]?.sortingFn as typeof fn;
    expect(inner).not.toBe(decSortingFn);
    expect(inner(mkRow(null), mkRow('1'), 'q')).toBe(1);
  });
});
