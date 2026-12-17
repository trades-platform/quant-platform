// Lightweight shape guards for qp-web payloads. Anything that does not match is rejected (null),
// so the UI shows UNOBSERVED/STALE instead of guessing a legal-looking state.

import { isDecStr } from '@/lib/num';
import type { ExecLinkState, MetaDoc, SseEventMap, SseEventName, ViewMeta } from '@/types/wire';

export const EXEC_LINK_STATES: readonly ExecLinkState[] = Object.freeze([
  'connecting',
  'live',
  'unresponsive',
  'lost',
  'stopped_clean',
  'not_running',
]);

const HEX32 = /^[0-9a-f]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;

function isObj(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

const decOrNull = (v: unknown): boolean => v === null || isDecStr(v);
const strOrNull = (v: unknown): boolean => v === null || typeof v === 'string';
const boolOrNull = (v: unknown): boolean => v === null || typeof v === 'boolean';
const isExecLinkState = (v: unknown): v is ExecLinkState =>
  typeof v === 'string' && (EXEC_LINK_STATES as readonly string[]).includes(v);

export function validateMeta(raw: unknown): MetaDoc | null {
  if (!isObj(raw) || !isObj(raw['web']) || !isObj(raw['expected']) || !isObj(raw['exec'])) return null;
  const web = raw['web'];
  const expected = raw['expected'];
  const execMeta = raw['exec'];
  if (typeof web['web_instance'] !== 'string' || !HEX32.test(web['web_instance'])) return null;
  if (typeof web['build_id'] !== 'string' || !HEX64.test(web['build_id'])) return null;
  for (const k of ['started_us', 'server_us', 'sse_clients', 'sse_clients_max', 'cache_entries', 'exec_reconnects']) {
    if (!isDecStr(web[k])) return null;
  }
  if (typeof expected['env'] !== 'string' || typeof expected['execution_group'] !== 'string') return null;
  const expDb = expected['db_id'];
  if (!(expDb === null || (typeof expDb === 'string' && HEX32.test(expDb)))) return null;
  if (!isExecLinkState(execMeta['state'])) return null;
  if (
    !isDecStr(execMeta['cache_epoch']) ||
    !decOrNull(execMeta['exec_fresh_us']) ||
    !decOrNull(execMeta['observed_boot_seq'])
  ) {
    return null;
  }
  if (
    !isObj(execMeta['start']) ||
    typeof execMeta['start']['allowed'] !== 'boolean' ||
    !strOrNull(execMeta['start']['reason'])
  ) {
    return null;
  }
  if (execMeta['connected'] !== null) {
    const c = execMeta['connected'];
    if (!isObj(c) || !isDecStr(c['boot_seq']) || !Array.isArray(c['capabilities'])) return null;
    if (c['capabilities'].some((x: unknown) => typeof x !== 'string')) return null;
    if (c['env'] !== expected['env'] || c['execution_group'] !== expected['execution_group']) return null;
    if (expDb !== null && c['db_id'] !== expDb) return null;
    if (execMeta['state'] !== 'live' && execMeta['state'] !== 'unresponsive') return null;
  }
  if (execMeta['last_known'] !== null) {
    const k = execMeta['last_known'];
    if (
      !isObj(k) ||
      !decOrNull(k['boot_seq']) ||
      !decOrNull(k['sampled_us']) ||
      !boolOrNull(k['process_alive'] ?? null)
    ) {
      return null;
    }
  }
  if (raw['launch'] !== null && raw['launch'] !== undefined) {
    const la = raw['launch'];
    if (!isObj(la) || typeof la['in_flight'] !== 'boolean' || typeof la['newer_than_status'] !== 'boolean') {
      return null;
    }
    if (
      typeof la['exit_code_known'] !== 'boolean' ||
      !decOrNull(la['exit_code']) ||
      !decOrNull(la['started_us'] ?? null)
    ) {
      return null;
    }
  }
  return raw as unknown as MetaDoc;
}

const EVENT_GUARDS: Readonly<Record<SseEventName, (d: Record<string, unknown>) => boolean>> = Object.freeze({
  hello: (d) =>
    typeof d['web_instance'] === 'string' &&
    HEX32.test(d['web_instance']) &&
    typeof d['build_id'] === 'string' &&
    HEX64.test(d['build_id']) &&
    typeof d['client_id'] === 'string' &&
    isDecStr(d['cache_epoch']) &&
    decOrNull(d['boot_seq']),
  upd: (d) => typeof d['key'] === 'string' && isDecStr(d['ver']) && isDecStr(d['cache_epoch']),
  stale: (d) =>
    d['all'] === true || (Array.isArray(d['keys']) && d['keys'].every((k: unknown) => typeof k === 'string')),
  fresh: (d) => isDecStr(d['web_now_us']) && decOrNull(d['exec_fresh_us']),
  ping: (d) => isDecStr(d['web_now_us']) && decOrNull(d['exec_fresh_us']),
  link: (d) =>
    isExecLinkState(d['state']) &&
    isDecStr(d['cache_epoch']) &&
    decOrNull(d['exec_fresh_us']) &&
    decOrNull(d['boot_seq']),
  job: (d) => typeof d['job_id'] === 'string' && typeof d['state'] === 'string',
  capacity: (d) => isDecStr(d['max_clients']),
});

/** Validate one SSE event payload; unknown names and malformed payloads return null. */
export function validateEvent<K extends SseEventName>(name: K, data: unknown): SseEventMap[K] | null;
export function validateEvent(name: string, data: unknown): SseEventMap[SseEventName] | null;
export function validateEvent(name: string, data: unknown): SseEventMap[SseEventName] | null {
  if (!(name in EVENT_GUARDS) || !isObj(data)) return null;
  const guard = EVENT_GUARDS[name as SseEventName];
  if (guard === undefined) return null;
  try {
    return guard(data) ? (data as unknown as SseEventMap[SseEventName]) : null;
  } catch {
    return null;
  }
}

/** Validate a view envelope meta object (§5.2). */
export function validateViewMeta(meta: unknown): meta is ViewMeta {
  return (
    isObj(meta) &&
    typeof meta['key'] === 'string' &&
    typeof meta['web_instance'] === 'string' &&
    HEX32.test(meta['web_instance']) &&
    isDecStr(meta['cache_epoch']) &&
    isDecStr(meta['ver']) &&
    decOrNull(meta['as_of_us']) &&
    decOrNull(meta['age_ms']) &&
    typeof meta['stale'] === 'boolean' &&
    strOrNull(meta['stale_reason'])
  );
}
