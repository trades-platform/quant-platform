// Lightweight shape guards for qp-web payloads. Anything that does not match is rejected (null), so the page shows
// UNOBSERVED/STALE instead of guessing a legal-looking state.
import { isDecStr } from './decimal.js';

export const EXEC_LINK_STATES = Object.freeze(['connecting', 'live', 'unresponsive', 'lost', 'stopped_clean', 'not_running']);
const HEX32 = /^[0-9a-f]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const decOrNull = (v) => v === null || isDecStr(v);
const strOrNull = (v) => v === null || typeof v === 'string';
const boolOrNull = (v) => v === null || typeof v === 'boolean';

export function validateMeta(raw) {
  if (!isObj(raw) || !isObj(raw.web) || !isObj(raw.expected) || !isObj(raw.exec)) return null;
  const { web, expected, exec: execMeta } = raw;
  if (!HEX32.test(web.web_instance) || !HEX64.test(web.build_id)) return null;
  for (const k of ['started_us', 'server_us', 'sse_clients', 'sse_clients_max', 'cache_entries', 'exec_reconnects']) {
    if (!isDecStr(web[k])) return null;
  }
  if (typeof expected.env !== 'string' || typeof expected.execution_group !== 'string') return null;
  if (!(expected.db_id === null || HEX32.test(expected.db_id))) return null;
  if (!EXEC_LINK_STATES.includes(execMeta.state)) return null;
  if (!isDecStr(execMeta.cache_epoch) || !decOrNull(execMeta.exec_fresh_us) || !decOrNull(execMeta.observed_boot_seq)) return null;
  if (!isObj(execMeta.start) || typeof execMeta.start.allowed !== 'boolean' || !strOrNull(execMeta.start.reason)) return null;
  if (execMeta.connected !== null) {
    const c = execMeta.connected;
    if (!isObj(c) || !isDecStr(c.boot_seq) || !Array.isArray(c.capabilities)) return null;
    if (c.capabilities.some((x) => typeof x !== 'string')) return null;
    if (c.env !== expected.env || c.execution_group !== expected.execution_group) return null;
    if (expected.db_id !== null && c.db_id !== expected.db_id) return null;
    if (!['live', 'unresponsive'].includes(execMeta.state)) return null;
  }
  if (execMeta.last_known !== null) {
    const k = execMeta.last_known;
    if (!isObj(k) || !decOrNull(k.boot_seq) || !decOrNull(k.sampled_us) || !boolOrNull(k.process_alive)) return null;
  }
  if (raw.launch !== null && raw.launch !== undefined) {
    const la = raw.launch;
    if (!isObj(la) || typeof la.in_flight !== 'boolean' || typeof la.newer_than_status !== 'boolean') return null;
    if (typeof la.exit_code_known !== 'boolean' || !decOrNull(la.exit_code) || !decOrNull(la.started_us)) return null;
  }
  return raw;
}

const EVENT_GUARDS = Object.freeze({
  hello: (d) => HEX32.test(d.web_instance) && HEX64.test(d.build_id) && typeof d.client_id === 'string' &&
    isDecStr(d.cache_epoch) && decOrNull(d.boot_seq),
  upd: (d) => typeof d.key === 'string' && isDecStr(d.ver) && isDecStr(d.cache_epoch),
  stale: (d) => d.all === true || (Array.isArray(d.keys) && d.keys.every((k) => typeof k === 'string')),
  fresh: (d) => isDecStr(d.web_now_us) && decOrNull(d.exec_fresh_us),
  ping: (d) => isDecStr(d.web_now_us) && decOrNull(d.exec_fresh_us),
  link: (d) => EXEC_LINK_STATES.includes(d.state) && isDecStr(d.cache_epoch) && decOrNull(d.exec_fresh_us) && decOrNull(d.boot_seq),
  job: (d) => typeof d.job_id === 'string' && typeof d.state === 'string',
  capacity: (d) => isDecStr(d.max_clients),
});

/** Validate one SSE event payload; unknown events and malformed payloads return null. */
export function validateEvent(name, data) {
  const guard = EVENT_GUARDS[name];
  if (guard === undefined || !isObj(data)) return null;
  try {
    return guard(data) ? data : null;
  } catch {
    return null;
  }
}

/** View envelope meta (§5.2). */
export function validateViewMeta(meta) {
  return isObj(meta) && typeof meta.key === 'string' && HEX32.test(meta.web_instance) && isDecStr(meta.cache_epoch) &&
    isDecStr(meta.ver) && decOrNull(meta.as_of_us) && decOrNull(meta.age_ms) && typeof meta.stale === 'boolean' &&
    strOrNull(meta.stale_reason);
}
