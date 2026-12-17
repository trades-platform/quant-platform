// Wire JSON serializer enforcing the qp-web integer contract:
//   - JsonNum is emitted verbatim as a raw JSON number
//   - strings (including DecStr / E4Str / E8Str / UsStr / VerStr) are emitted as JSON strings
//   - raw JavaScript `number` (and bigint / function / symbol) throws TypeError so no
//     IEEE-754 double can ever reach a qp-web write endpoint.

import { JsonNum } from './lossless';

export type WirePrimitive = null | boolean | string | JsonNum;
export type WireValue =
  | WirePrimitive
  | readonly WireValue[]
  | ReadonlyMap<string, WireValue>
  | { readonly [key: string]: WireValue | undefined };

function encodeWire(value: unknown, path: string): string {
  if (value === null) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return JSON.stringify(value);
  if (value instanceof JsonNum) return value.raw;
  if (typeof value === 'number') {
    throw new TypeError(`wireJson: raw JS number forbidden at ${path} (${String(value)})`);
  }
  if (typeof value === 'bigint' || typeof value === 'function' || typeof value === 'symbol') {
    throw new TypeError(`wireJson: unsupported ${typeof value} at ${path}`);
  }
  if (Array.isArray(value)) {
    const parts: string[] = [];
    for (let i = 0; i < value.length; i += 1) {
      const elem: unknown = value[i];
      if (elem === undefined) {
        parts.push('null');
      } else {
        parts.push(encodeWire(elem, `${path}[${i}]`));
      }
    }
    return `[${parts.join(',')}]`;
  }
  if (value instanceof Map) {
    const parts: string[] = [];
    for (const [k, v] of value.entries()) {
      if (typeof k !== 'string') throw new TypeError(`wireJson: non-string Map key at ${path}`);
      if (v === undefined) continue;
      parts.push(`${JSON.stringify(k)}:${encodeWire(v, `${path}.${k}`)}`);
    }
    return `{${parts.join(',')}}`;
  }
  if (typeof value === 'object') {
    const rec = value as Record<string, unknown>;
    const parts: string[] = [];
    for (const k of Object.keys(rec)) {
      const v = rec[k];
      if (v === undefined) continue;
      parts.push(`${JSON.stringify(k)}:${encodeWire(v, `${path}.${k}`)}`);
    }
    return `{${parts.join(',')}}`;
  }
  throw new TypeError(`wireJson: unsupported value at ${path}`);
}

/** Serialize an outbound qp-web payload. Throws TypeError on any JS `number`. */
export function wireJson(value: unknown): string {
  if (value === undefined) throw new TypeError('wireJson: top-level value cannot be undefined');
  return encodeWire(value, '$');
}

/** Parse JSON from trusted local storage (sessionStorage ledgers/drafts). Returns null on error. */
export function parseStoredJson(raw: string): unknown {
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
}

/** Serialize local storage records (receipts, wizard drafts). */
export function stringifyStoredJson(value: unknown): string {
  return JSON.stringify(value);
}
