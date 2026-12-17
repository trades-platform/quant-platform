import { describe, expect, it } from 'vitest';

import { asDec, asE4 } from '@/lib/num';
import { JsonError, JsonNum, parseJson, stringifyJson, wireJson } from './index';

describe('lib/json lossless', () => {
  it('keeps numbers as their exact raw text beyond 2^53', () => {
    const v = parseJson('{"a": 9007199254740993, "b": -0.10, "c": 1e3, "d": [0, 18446744073709551616]}');
    expect(v).toBeInstanceOf(Map);
    const map = v as Map<string, unknown>;
    const a = map.get('a') as JsonNum;
    const b = map.get('b') as JsonNum;
    const c = map.get('c') as JsonNum;
    const d = map.get('d') as JsonNum[];
    expect(a).toBeInstanceOf(JsonNum);
    expect(a.raw).toBe('9007199254740993');
    expect(a.isInteger).toBe(true);
    expect(b.raw).toBe('-0.10');
    expect(b.isInteger).toBe(false);
    expect(c.raw).toBe('1e3');
    expect(d[1]?.raw).toBe('18446744073709551616');
  });

  it('preserves member order including integer-like keys', () => {
    const v = parseJson('{"b":1,"10":2,"a":3,"2":4}') as Map<string, unknown>;
    expect([...v.keys()]).toEqual(['b', '10', 'a', '2']);
    expect(stringifyJson(v as Map<string, never>)).toBe('{"b":1,"10":2,"a":3,"2":4}');
  });

  it('round-trips losslessly and pretty-prints', () => {
    const text = '{"x":[true,false,null,"s\\u00e9\\n"],"n":123456789012345678901234567890,"e":{}}';
    expect(stringifyJson(parseJson(text))).toBe(
      '{"x":[true,false,null,"s\u00e9\\n"],"n":123456789012345678901234567890,"e":{}}',
    );
    expect(stringifyJson(parseJson('{"a":[1,{"b":2}]}'), 2)).toBe(
      '{\n  "a": [\n    1,\n    {\n      "b": 2\n    }\n  ]\n}',
    );
    expect(parseJson('"\\ud83d\\ude00"')).toBe('\u{1f600}');
    expect(parseJson(' [] ')).toEqual([]);
  });

  it('strictly rejects duplicate keys, comments, trailing commas, leading zeros, NaN, lone surrogates', () => {
    const cases: Record<string, string> = {
      '{"a":1,"a":2}': 'DUPLICATE_KEY',
      '[1,]': 'UNEXPECTED_TOKEN',
      '{"a":1,}': 'EXPECTED_KEY',
      '01': 'BAD_NUMBER',
      '1.': 'BAD_NUMBER',
      '-': 'UNEXPECTED_TOKEN',
      '+1': 'UNEXPECTED_TOKEN',
      NaN: 'UNEXPECTED_TOKEN',
      Infinity: 'UNEXPECTED_TOKEN',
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
      let caught: unknown = null;
      try {
        parseJson(text);
      } catch (e) {
        caught = e;
      }
      expect(caught).toBeInstanceOf(JsonError);
      expect((caught as JsonError).code).toBe(code);
    }
  });

  it('enforces depth/size limits and reports exact line/column', () => {
    expect(() => parseJson('['.repeat(33) + ']'.repeat(33))).toThrow(/TOO_DEEP/);
    expect(() => parseJson('['.repeat(32) + ']'.repeat(32))).not.toThrow();
    expect(() => parseJson('1', { maxLength: 0 })).toThrow(/TOO_LARGE/);
    try {
      parseJson('{\n  "a": 1,\n  "a": 2\n}');
      expect.unreachable();
    } catch (e) {
      const err = e as JsonError;
      expect(err.code).toBe('DUPLICATE_KEY');
      expect(err.line).toBe(3);
      expect(err.col).toBe(3);
    }
  });
});

describe('lib/json wireJson', () => {
  it('emits JsonNum raw and branded DecStr/E4Str as strings', () => {
    const payload = {
      boot_seq: asDec('9007199254740993'),
      price_e4: asE4('1234500'),
      raw_param: new JsonNum('9007199254740993'),
      flag: true,
      empty: null,
      omitted: undefined,
      arr: [new JsonNum('0.05'), asDec('42')],
    };
    expect(wireJson(payload)).toBe(
      '{"boot_seq":"9007199254740993","price_e4":"1234500","raw_param":9007199254740993,"flag":true,"empty":null,"arr":[0.05,"42"]}',
    );
  });

  it('preserves Map key order in wireJson', () => {
    const m = new Map<string, unknown>([
      ['b', new JsonNum('1')],
      ['10', asDec('2')],
      ['a', 'ok'],
    ]);
    expect(wireJson(m)).toBe('{"b":1,"10":"2","a":"ok"}');
  });

  it('throws TypeError on any raw JavaScript number or bigint anywhere in the tree', () => {
    expect(() => wireJson(42)).toThrow(TypeError);
    expect(() => wireJson({ a: 1 })).toThrow(TypeError);
    expect(() => wireJson({ nested: [{ price: 12.34 }] })).toThrow(TypeError);
    expect(() => wireJson(new Map([['x', 0]]))).toThrow(TypeError);
    expect(() => wireJson({ big: 10n })).toThrow(TypeError);
  });
});
