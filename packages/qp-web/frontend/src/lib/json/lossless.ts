// Strict, lossless JSON reader/writer (RFC 8259).
// Numbers are kept as their original text (JsonNum), object member order is kept (Map),
// duplicate keys, comments, trailing commas, leading zeros, NaN/Infinity, lone surrogates,
// and raw control characters are rejected.

export class JsonNum {
  readonly raw: string;

  constructor(raw: string) {
    this.raw = raw;
    Object.freeze(this);
  }

  get isInteger(): boolean {
    return /^-?(0|[1-9][0-9]*)$/.test(this.raw);
  }
}

export type JsonValue = null | boolean | string | JsonNum | JsonValue[] | Map<string, JsonValue>;

export class JsonError extends Error {
  readonly code: string;
  readonly pos: number;
  readonly line: number;
  readonly col: number;

  constructor(code: string, pos: number, text: string) {
    let line = 1;
    let col = 1;
    for (let i = 0; i < pos && i < text.length; i += 1) {
      if (text[i] === '\n') {
        line += 1;
        col = 1;
      } else {
        col += 1;
      }
    }
    super(`${code} at line ${line} column ${col}`);
    this.name = 'JsonError';
    this.code = code;
    this.pos = pos;
    this.line = line;
    this.col = col;
  }
}

export interface ParseJsonOptions {
  readonly maxDepth?: number;
  readonly maxLength?: number;
}

const NUMBER_RE = /-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/y;
const WS = new Set([' ', '\t', '\n', '\r']);
const ESC: Readonly<Record<string, string>> = {
  '"': '"',
  '\\': '\\',
  '/': '/',
  b: '\b',
  f: '\f',
  n: '\n',
  r: '\r',
  t: '\t',
};

export const DEFAULT_MAX_DEPTH = 32;
export const DEFAULT_MAX_LENGTH = 65536;

/** RFC 8259 string quoting without calling JSON.stringify. */
export function escapeJsonString(s: string): string {
  let out = '"';
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i] ?? '';
    const code = s.charCodeAt(i);
    if (ch === '"') out += '\\"';
    else if (ch === '\\') out += '\\\\';
    else if (code === 0x08) out += '\\b';
    else if (code === 0x0c) out += '\\f';
    else if (code === 0x0a) out += '\\n';
    else if (code === 0x0d) out += '\\r';
    else if (code === 0x09) out += '\\t';
    else if (code < 0x20) out += `\\u${code.toString(16).padStart(4, '0')}`;
    else out += ch;
  }
  return `${out}"`;
}

export function parseJson(text: string, opts: ParseJsonOptions = {}): JsonValue {
  const maxDepth = opts.maxDepth ?? DEFAULT_MAX_DEPTH;
  const maxLength = opts.maxLength ?? DEFAULT_MAX_LENGTH;
  if (typeof text !== 'string') throw new TypeError('parseJson expects a string');
  if (text.length > maxLength) throw new JsonError('TOO_LARGE', 0, text);
  let i = 0;

  const fail = (code: string, at = i): never => {
    throw new JsonError(code, at, text);
  };
  const ws = (): void => {
    while (i < text.length && WS.has(text[i] ?? '')) i += 1;
  };
  const expect = (ch: string): void => {
    if (text[i] !== ch) fail(`EXPECTED_${escapeJsonString(ch)}`);
    i += 1;
  };

  const readString = (): string => {
    expect('"');
    let out = '';
    for (;;) {
      if (i >= text.length) fail('UNTERMINATED_STRING');
      const c = text[i] ?? '';
      const code = text.charCodeAt(i);
      if (c === '"') {
        i += 1;
        return out;
      }
      if (code < 0x20) fail('CONTROL_CHAR');
      if (code >= 0xd800 && code <= 0xdfff) {
        const next = text.charCodeAt(i + 1);
        if (code > 0xdbff || !(next >= 0xdc00 && next <= 0xdfff)) fail('LONE_SURROGATE');
        out += c + (text[i + 1] ?? '');
        i += 2;
        continue;
      }
      if (c !== '\\') {
        out += c;
        i += 1;
        continue;
      }
      const e = text[i + 1] ?? '';
      if (e === 'u') {
        const hex = text.slice(i + 2, i + 6);
        if (!/^[0-9a-fA-F]{4}$/.test(hex)) fail('BAD_ESCAPE');
        const unit = Number.parseInt(hex, 16);
        i += 6;
        if (unit >= 0xd800 && unit <= 0xdbff) {
          const low = text.slice(i, i + 6);
          if (!/^\\u[dD][c-fC-F][0-9a-fA-F]{2}$/.test(low)) fail('LONE_SURROGATE');
          out += String.fromCharCode(unit, Number.parseInt(low.slice(2), 16));
          i += 6;
        } else if (unit >= 0xdc00 && unit <= 0xdfff) {
          fail('LONE_SURROGATE', i - 6);
        } else {
          out += String.fromCharCode(unit);
        }
        continue;
      }
      const mapped = ESC[e];
      if (mapped === undefined) fail('BAD_ESCAPE');
      out += mapped;
      i += 2;
    }
  };

  const readValue = (depth: number): JsonValue => {
    if (depth > maxDepth) fail('TOO_DEEP');
    ws();
    const c = text[i];
    if (c === '{') {
      i += 1;
      const obj = new Map<string, JsonValue>();
      ws();
      if (text[i] === '}') {
        i += 1;
        return obj;
      }
      for (;;) {
        ws();
        const at = i;
        if (text[i] !== '"') fail('EXPECTED_KEY');
        const key = readString();
        if (obj.has(key)) fail('DUPLICATE_KEY', at);
        ws();
        expect(':');
        obj.set(key, readValue(depth + 1));
        ws();
        if (text[i] === ',') {
          i += 1;
          continue;
        }
        expect('}');
        return obj;
      }
    }
    if (c === '[') {
      i += 1;
      const arr: JsonValue[] = [];
      ws();
      if (text[i] === ']') {
        i += 1;
        return arr;
      }
      for (;;) {
        arr.push(readValue(depth + 1));
        ws();
        if (text[i] === ',') {
          i += 1;
          continue;
        }
        expect(']');
        return arr;
      }
    }
    if (c === '"') return readString();
    if (text.startsWith('true', i)) {
      i += 4;
      return true;
    }
    if (text.startsWith('false', i)) {
      i += 5;
      return false;
    }
    if (text.startsWith('null', i)) {
      i += 4;
      return null;
    }
    NUMBER_RE.lastIndex = i;
    const m = NUMBER_RE.exec(text);
    if (m === null || m[0] === '' || m[0] === '-') {
      throw new JsonError('UNEXPECTED_TOKEN', i, text);
    }
    i += m[0].length;
    const nextCh = text[i];
    if (nextCh !== undefined && /[0-9.eE+-]/.test(nextCh)) {
      throw new JsonError('BAD_NUMBER', i, text);
    }
    return new JsonNum(m[0]);
  };

  const value = readValue(1);
  ws();
  if (i !== text.length) fail('TRAILING_DATA');
  return value;
}

/** Serialize a parseJson() value; numbers are emitted verbatim from their raw text. */
export function stringifyJson(value: JsonValue, indent = 0, level = 0): string {
  const pad = indent > 0 ? `\n${' '.repeat(indent * (level + 1))}` : '';
  const end = indent > 0 ? `\n${' '.repeat(indent * level)}` : '';
  const sep = indent > 0 ? ': ' : ':';
  if (value === null) return 'null';
  if (value === true) return 'true';
  if (value === false) return 'false';
  if (typeof value === 'string') return escapeJsonString(value);
  if (value instanceof JsonNum) return value.raw;
  if (Array.isArray(value)) {
    if (value.length === 0) return '[]';
    return `[${value.map((v) => pad + stringifyJson(v, indent, level + 1)).join(',')}${end}]`;
  }
  if (value instanceof Map) {
    if (value.size === 0) return '{}';
    const items: string[] = [];
    for (const [k, v] of value) {
      items.push(`${pad}${escapeJsonString(k)}${sep}${stringifyJson(v, indent, level + 1)}`);
    }
    return `{${items.join(',')}${end}}`;
  }
  throw new TypeError('stringifyJson: unsupported value');
}
