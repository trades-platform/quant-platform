import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const d = await import(lib('decimal.js'));

test('canonical decimal strings only', () => {
  for (const s of ['0', '7', '-12', '9223372036854775807', '-9223372036854775808']) assert.ok(d.isDecStr(s), s);
  for (const s of ['-0', '01', '+1', '1.0', '1e3', ' 1', '', '١', 7, null, undefined, '0x10']) assert.ok(!d.isDecStr(s), String(s));
  assert.throws(() => d.toBig('1.5'), TypeError);
});

test('values beyond 2^53 survive exactly', () => {
  const big = '9007199254740993';
  assert.equal(d.fmtInt(big), '9,007,199,254,740,993');
  assert.equal(d.cmpDec(big, '9007199254740992'), 1);
  assert.equal(d.addDec(big, '1'), '9007199254740994');
  assert.equal(d.sumDec(['60000000', '40000000']), '100000000');
  assert.equal(d.rawFixed('9223372036854775807', 4), '922337203685477.5807');
});

test('null renders as em dash, zero as zero', () => {
  assert.equal(d.fmtMoneyE4(null), '\u2014');
  assert.equal(d.fmtMoneyE4(undefined), '\u2014');
  assert.equal(d.fmtMoneyE4('0'), '0.00');
  assert.equal(d.fmtInt('0'), '0');
  assert.equal(d.fmtBp(null), '\u2014');
  assert.equal(d.fmtMs(null), '\u2014');
  assert.equal(d.rawFixed(null, 4), '');
});

test('_e4 money never rounds', () => {
  assert.equal(d.fmtMoneyE4('12345678900'), '1,234,567.89');
  assert.equal(d.fmtMoneyE4('12345678912'), '1,234,567.8912');
  assert.equal(d.fmtMoneyE4('12345678910'), '1,234,567.891');
  assert.equal(d.fmtMoneyE4('1'), '0.0001');
  assert.equal(d.fmtMoneyE4('-5'), '\u22120.0005');
  assert.equal(d.fmtMoneyE4('-12300'), '\u22121.23');
  assert.equal(d.fmtMoneyE4('12300', { signed: true }), '+1.23');
  assert.equal(d.fmtMoneyE4('0', { signed: true }), '0.00');
});

test('column-adaptive fraction width keeps decimal points aligned', () => {
  const col = ['12345678900', '10000', null, '12345678912'];
  const w = d.columnFracDigits(col, 4, 2);
  assert.equal(w, 4);
  assert.deepEqual(col.map((v) => d.fmtMoneyE4(v, { fracDigits: w })), [
    '1,234,567.8900', '1.0000', '\u2014', '1,234,567.8912',
  ]);
  assert.equal(d.columnFracDigits(['10000', '20000'], 4, 2), 2);
  assert.equal(d.fmtPriceE4('123400', { fracDigits: 1 }), '12.34');
});

test('_e8 share, _bp, _ms', () => {
  assert.equal(d.fmtShareE8('100000000'), '100%');
  assert.equal(d.fmtShareE8('60000000'), '60%');
  assert.equal(d.fmtShareE8('33333333'), '33.333333%');
  assert.equal(d.fmtShareE8('1'), '0.000001%');
  assert.equal(d.fmtBp('150'), '150 bp');
  assert.equal(d.fmtMs('350'), '350 ms');
  assert.equal(d.fmtMs('1200'), '1.2 s');
  assert.equal(d.fmtMs('61234'), '61.234 s');
  assert.equal(d.fmtMs('-999'), '\u2212999 ms');
});

test('parseFixed: exact scaling and strict rejection', () => {
  const ok = (t, s, v, o) => assert.deepEqual(d.parseFixed(t, s, o), { ok: true, value: v }, t);
  const bad = (t, s, e, o) => assert.deepEqual(d.parseFixed(t, s, o), { ok: false, error: e }, t);
  ok('123.45', 4, '1234500');
  ok('1,234,567.8912', 4, '12345678912');
  ok('  7 ', 4, '70000');
  ok('-0.00', 4, '0');
  ok('-1.5', 4, '-15000');
  ok('1.', 4, '10000');
  ok('922337203685477.5807', 4, '9223372036854775807');
  ok('60', 6, '60000000');
  bad('', 4, 'EMPTY');
  bad('1.23456', 4, 'TOO_MANY_DECIMALS');
  bad('1e3', 4, 'SYNTAX');
  bad('+1', 4, 'SYNTAX');
  bad('１２', 4, 'SYNTAX');
  bad('1,23', 4, 'SYNTAX');
  bad('12,3456', 0, 'SYNTAX');
  bad('.5', 4, 'SYNTAX');
  bad('-', 4, 'SYNTAX');
  bad('922337203685477.5808', 4, 'OUT_OF_RANGE');
  bad('0', 0, 'BELOW_MIN', { min: '1' });
  bad('101', 0, 'ABOVE_MAX', { max: '100' });
  ok('9007199254740993', 0, '9007199254740993');
  assert.deepEqual(d.parseIntStr('42'), { ok: true, value: '42' });
  assert.deepEqual(d.parseFixed(42, 0), { ok: false, error: 'SYNTAX' });
});

test('round trip: format then parse yields the same scaled integer', () => {
  for (const s of ['0', '1', '-1', '12345678912', '9007199254740993', '-9223372036854775808']) {
    const text = d.rawFixed(s, 4);
    assert.deepEqual(d.parseFixed(text, 4), { ok: true, value: s }, s);
  }
});
