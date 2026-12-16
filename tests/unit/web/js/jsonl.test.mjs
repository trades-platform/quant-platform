import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const { parseJson, stringifyJson, JsonNum, JsonError } = await import(lib('jsonl.js'));

test('numbers keep their exact text', () => {
  const v = parseJson('{"a": 9007199254740993, "b": -0.10, "c": 1e3, "d": [0, 18446744073709551616]}');
  assert.ok(v instanceof Map);
  assert.ok(v.get('a') instanceof JsonNum);
  assert.equal(v.get('a').raw, '9007199254740993');
  assert.equal(v.get('a').isInteger, true);
  assert.equal(v.get('b').raw, '-0.10');
  assert.equal(v.get('b').isInteger, false);
  assert.equal(v.get('c').raw, '1e3');
  assert.equal(v.get('d')[1].raw, '18446744073709551616');
});

test('member order is preserved, including integer-like keys', () => {
  const v = parseJson('{"b":1,"10":2,"a":3,"2":4}');
  assert.deepEqual([...v.keys()], ['b', '10', 'a', '2']);
  assert.equal(stringifyJson(v), '{"b":1,"10":2,"a":3,"2":4}');
});

test('lossless round trip and pretty print', () => {
  const text = '{"x":[true,false,null,"s\\u00e9\\n"],"n":123456789012345678901234567890,"e":{}}';
  assert.equal(stringifyJson(parseJson(text)), '{"x":[true,false,null,"s\u00e9\\n"],"n":123456789012345678901234567890,"e":{}}');
  assert.equal(stringifyJson(parseJson('{"a":[1,{"b":2}]}'), 2), '{\n  "a": [\n    1,\n    {\n      "b": 2\n    }\n  ]\n}');
  assert.equal(parseJson('"\\ud83d\\ude00"'), '\u{1f600}');
  assert.deepEqual(parseJson(' [] '), []);
});

test('strict rejections', () => {
  const cases = {
    '{"a":1,"a":2}': 'DUPLICATE_KEY',
    '[1,]': 'UNEXPECTED_TOKEN',
    '{"a":1,}': 'EXPECTED_KEY',
    '01': 'BAD_NUMBER',
    '1.': 'BAD_NUMBER',
    '-': 'UNEXPECTED_TOKEN',
    '+1': 'UNEXPECTED_TOKEN',
    'NaN': 'UNEXPECTED_TOKEN',
    'Infinity': 'UNEXPECTED_TOKEN',
    '// c\n1': 'UNEXPECTED_TOKEN',
    "{'a':1}": 'EXPECTED_KEY',
    '"a\tb"': 'CONTROL_CHAR',
    '"\\x41"': 'BAD_ESCAPE',
    '"\\ud800"': 'LONE_SURROGATE',
    '"\\udc00"': 'LONE_SURROGATE',
    '"abc': 'UNTERMINATED_STRING',
    '1 2': 'TRAILING_DATA',
    '': 'UNEXPECTED_TOKEN',
  };
  for (const [text, code] of Object.entries(cases)) {
    assert.throws(() => parseJson(text), (e) => e instanceof JsonError && e.code === code, `${JSON.stringify(text)} -> ${code}`);
  }
});

test('depth and size limits; error position', () => {
  assert.throws(() => parseJson('['.repeat(33) + ']'.repeat(33)), (e) => e.code === 'TOO_DEEP');
  assert.doesNotThrow(() => parseJson('['.repeat(32) + ']'.repeat(32)));
  assert.throws(() => parseJson('1', { maxLength: 0 }), (e) => e.code === 'TOO_LARGE');
  try {
    parseJson('{\n  "a": 1,\n  "a": 2\n}');
    assert.fail('expected error');
  } catch (e) {
    assert.equal(e.line, 3);
    assert.equal(e.col, 3);
  }
});
