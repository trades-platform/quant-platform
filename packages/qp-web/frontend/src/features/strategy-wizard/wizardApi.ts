// Deploy-tool and validation calls used by the strategy wizard (GET/POST /api/deploy/*, POST /api/validate/strategy-spec).
// Tool output shapes are normalised defensively: the wizard never guesses a value the tool did not report.

import { getJson, postJson } from '@/lib/api';
import { JsonNum, parseJson, type JsonValue } from '@/lib/json';
import type { ParamsCheckRecord, ValidationRecord } from '@/lib/domain';
import type { DeployJobResponse, DeployJobsResponse, DeployJobView } from '@/types/wire';

export const SHA256_RE = /^[0-9a-f]{64}$/;
const INT_RE = /^-?(0|[1-9][0-9]*)$/;
const ZERO_HASH = '0'.repeat(64);

export interface EntryPointOption {
  readonly name: string;
  readonly value: string;
}

export interface WheelOption {
  readonly wheel: string;
  readonly sha256: string;
  readonly dist: string | null;
  readonly version: string | null;
  readonly entryPoints: readonly EntryPointOption[];
  readonly usable: boolean;
  readonly error: string | null;
}

export interface EnvOption {
  readonly envId: string;
  readonly state: string | null;
  readonly refs: readonly string[];
}

export type ToolReply<T> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly code: string; readonly detail: string | null; readonly http: number | null };

type Rec = Readonly<Record<string, unknown>>;

const isRec = (v: unknown): v is Rec => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === 'string' && v.length > 0 ? v : null);
const strList = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []);

function failure(http: number | null, body: unknown): { ok: false; code: string; detail: string | null; http: number | null } {
  const b = isRec(body) ? body : {};
  const code = str(b['code']) ?? (http === null ? 'E_NETWORK' : `HTTP_${http}`);
  const detail = str(b['field']) ?? str(b['detail']) ?? str(b['reason']) ?? null;
  return { ok: false, code, detail, http };
}

/** Wheelhouse scan (`qp deploy list`): a list, or `{wheels: [...]}`; entry points as `{name, value}` or plain strings. */
export function normalizeWheels(result: unknown): WheelOption[] {
  const rows: unknown[] = Array.isArray(result) ? result : isRec(result) && Array.isArray(result['wheels']) ? result['wheels'] : [];
  const out: WheelOption[] = [];
  for (const r of rows) {
    if (!isRec(r)) continue;
    const wheel = str(r['wheel']) ?? str(r['filename']);
    const sha256 = str(r['sha256']);
    if (wheel === null || sha256 === null) continue;
    const eps: EntryPointOption[] = [];
    for (const e of Array.isArray(r['entry_points']) ? r['entry_points'] : []) {
      if (typeof e === 'string') eps.push({ name: e, value: e });
      else if (isRec(e) && str(e['value'])) eps.push({ name: str(e['name']) ?? String(e['value']), value: String(e['value']) });
    }
    out.push({
      wheel,
      sha256,
      dist: str(r['dist']),
      version: str(r['version']),
      entryPoints: eps,
      usable: r['usable'] !== false,
      error: str(r['error']),
    });
  }
  return out;
}

/** Sealed environments (`qp deploy gc --list`): `{envs: [{env_id, state, refs}]}`. */
export function normalizeEnvs(result: unknown): EnvOption[] {
  const rows: unknown[] = isRec(result) && Array.isArray(result['envs']) ? result['envs'] : Array.isArray(result) ? result : [];
  const out: EnvOption[] = [];
  for (const r of rows) {
    if (!isRec(r)) continue;
    const envId = str(r['env_id']);
    if (envId === null) continue;
    out.push({ envId, state: str(r['state']), refs: strList(r['refs']) });
  }
  return out;
}

async function getTool(tool: 'catalog' | 'envs', signal?: AbortSignal): Promise<ToolReply<unknown>> {
  const r = await getJson<Rec>(`/api/deploy/${tool}`, signal);
  if (r.http === 200 && isRec(r.body)) return { ok: true, value: r.body['result'] ?? r.body };
  return failure(r.http, r.body);
}

export async function fetchWheels(signal?: AbortSignal): Promise<ToolReply<WheelOption[]>> {
  const r = await getTool('catalog', signal);
  return r.ok ? { ok: true, value: normalizeWheels(r.value) } : r;
}

export async function fetchEnvs(signal?: AbortSignal): Promise<ToolReply<EnvOption[]>> {
  const r = await getTool('envs', signal);
  return r.ok ? { ok: true, value: normalizeEnvs(r.value) } : r;
}

export async function fetchJobs(signal?: AbortSignal): Promise<ToolReply<readonly DeployJobView[]>> {
  const r = await getJson<DeployJobsResponse>('/api/deploy/jobs', signal);
  if (r.http === 200 && r.body && Array.isArray(r.body.jobs)) return { ok: true, value: r.body.jobs };
  return failure(r.http, r.body);
}

export async function fetchJob(jobId: string, signal?: AbortSignal): Promise<ToolReply<DeployJobView>> {
  const r = await getJson<DeployJobResponse>(`/api/deploy/jobs/${encodeURIComponent(jobId)}`, signal);
  if (r.http === 200 && r.body && isRec(r.body.job)) return { ok: true, value: r.body.job };
  return failure(r.http, r.body);
}

export async function startBuildEnv(wheel: string): Promise<ToolReply<DeployJobView>> {
  const r = await postJson('/api/deploy/jobs', { kind: 'build-env', request: { wheel } });
  const env = r.env as Rec | null;
  if (r.http === 202 && env && isRec(env['job'])) return { ok: true, value: env['job'] as unknown as DeployJobView };
  return failure(r.http, env);
}

export async function cancelBuildEnv(jobId: string): Promise<ToolReply<true>> {
  const r = await postJson(`/api/deploy/jobs/${encodeURIComponent(jobId)}/cancel`, {});
  if (r.http === 202) return { ok: true, value: true };
  return failure(r.http, r.env);
}

export const TERMINAL_JOB_STATES: ReadonlySet<string> = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED', 'ABANDONED']);

/** env_id a finished build produced; only a SUCCEEDED job yields one. */
export function jobEnvId(job: DeployJobView): string | null {
  if (job.state !== 'SUCCEEDED') return null;
  const id = job.result?.env_id ?? job.env_id ?? null;
  return id !== null && SHA256_RE.test(id) ? id : null;
}

/** `POST /api/deploy/check-params`: strict Params decode, canonical params text and the normalised trigger plan. */
export async function checkParams(input: { envId: string; entryPoint: string; paramsText: string }): Promise<ParamsCheckRecord> {
  const r = await postJson('/api/deploy/check-params', {
    env_id: input.envId,
    entry_point: input.entryPoint,
    params_text: input.paramsText,
  });
  const env = r.env as Rec | null;
  const res = env && r.http === 200 && isRec(env['result']) ? env['result'] : null;
  if (res === null) {
    const f = failure(r.http, env);
    return {
      ok: false,
      errors: [`${f.code}${f.detail ? `: ${f.detail}` : ''}`],
      warnings: [],
      paramsCanonical: null,
      paramsHash: null,
      planHash: null,
      summary: null,
      capabilities: [],
    };
  }
  const canonical = typeof res['params_canonical'] === 'string' ? res['params_canonical'] : null;
  const hash = str(res['params_canonical_sha256']) ?? str(res['params_hash']);
  const ok = res['ok'] === true && canonical !== null && hash !== null && SHA256_RE.test(hash);
  const errors = strList(res['errors']);
  if (res['ok'] === true && !ok) errors.push('check-params: 工具未返回 params_canonical / params_hash，无法登记');
  return {
    ok,
    errors,
    warnings: strList(res['warnings']),
    paramsCanonical: canonical,
    paramsHash: hash,
    planHash: str(res['plan_hash']),
    summary: isRec(res['summary']) ? res['summary'] : null,
    capabilities: strList(res['capabilities']),
  };
}

export type BookWire = { readonly [k: string]: BookWireValue };
export type BookWireValue = null | boolean | string | readonly BookWireValue[] | BookWire;

function toBookWire(v: JsonValue, path: string): BookWireValue {
  if (v === null || typeof v === 'boolean' || typeof v === 'string') return v;
  if (v instanceof JsonNum) {
    // The qp-web int codec takes integers as canonical decimal strings: transcribe the literal digits (no float).
    if (INT_RE.test(v.raw)) return v.raw;
    throw new BookConfigError(`${path}: 不允许小数或指数（使用 _e4 / _e8 整数单位）`);
  }
  if (Array.isArray(v)) return v.map((x, i) => toBookWire(x, `${path}[${i}]`));
  const out: Record<string, BookWireValue> = {};
  for (const [k, x] of v) out[k] = toBookWire(x, `${path}.${k}`);
  return out;
}

export class BookConfigError extends Error {}

/** Operator book_config text → wire object (integers as decimal strings, verbatim digits). Throws BookConfigError. */
export function bookConfigWire(text: string): BookWire {
  let parsed: JsonValue;
  try {
    parsed = parseJson(text);
  } catch (err) {
    throw new BookConfigError(`book_config: 不是严格 JSON（${err instanceof Error ? err.message : String(err)}）`);
  }
  if (!(parsed instanceof Map)) throw new BookConfigError('book_config: 顶层必须是 JSON 对象');
  return toBookWire(parsed, 'book_config') as BookWire;
}

/** The `book` id declared in a book_config text, if it parses. */
export function bookIdOf(text: string | null | undefined): string | null {
  if (!text) return null;
  try {
    const v = parseJson(text);
    if (!(v instanceof Map)) return null;
    const b = v.get('book');
    return typeof b === 'string' ? b : null;
  } catch {
    return null;
  }
}

export interface GenerationSpecWire {
  readonly wheel_sha256: string;
  readonly entry_point: string;
  readonly env_id: string;
  readonly params_hash: string;
  readonly book_cfg_hash: string;
}

export interface ValidateInput {
  readonly strategyId: string;
  readonly wheelSha256: string;
  readonly entryPoint: string;
  readonly envId: string;
  readonly paramsCanonical: string;
  readonly paramsHash: string;
  readonly bookText: string;
  /** Last canonical book hash qp-exec reported (skips the first probe when still current). */
  readonly bookCfgHashHint: string | null;
}

async function validateOnce(input: ValidateInput, book: BookWire, bookCfgHash: string): Promise<{ http: number | null; env: Rec | null }> {
  const r = await postJson('/api/validate/strategy-spec', {
    strategy_id: input.strategyId,
    spec: {
      wheel_sha256: input.wheelSha256,
      entry_point: input.entryPoint,
      env_id: input.envId,
      params_hash: input.paramsHash,
      book_cfg_hash: bookCfgHash,
    },
    params_canonical: input.paramsCanonical,
    book_config: book,
  });
  return { http: r.http, env: r.env as Rec | null };
}

function invalid(errors: string[]): ValidationRecord {
  return { valid: false, errors, warnings: [], configSha256: null };
}

/**
 * Side-effect-free `strat_validate`. The canonical book_config hash is computed by qp-exec (complete form with defaults),
 * so a first answer that only disagrees on `spec.book_cfg_hash` is re-asked once with the hash qp-exec reported.
 */
export async function validateStrategySpec(input: ValidateInput): Promise<ValidationRecord> {
  let book: BookWire;
  try {
    book = bookConfigWire(input.bookText);
  } catch (err) {
    return invalid([err instanceof Error ? err.message : String(err)]);
  }
  let hash = input.bookCfgHashHint ?? ZERO_HASH;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const { http, env } = await validateOnce(input, book, hash);
    const res = http === 200 && env && isRec(env['result']) ? env['result'] : null;
    if (res === null) {
      const f = failure(http, env);
      return invalid([`${f.detail ?? 'strat_validate'}: ${f.code}`]);
    }
    const cfg = str(res['config_sha256']);
    const errors = strList(res['errors']);
    const onlyHash = errors.length > 0 && errors.every((e) => e.startsWith('spec.book_cfg_hash'));
    if (onlyHash && cfg !== null && cfg !== hash && attempt === 0) {
      hash = cfg;
      continue;
    }
    return { valid: res['valid'] === true && errors.length === 0, errors, warnings: strList(res['warnings']), configSha256: cfg };
  }
  return invalid(['strat_validate: 未取得一致的 book_cfg_hash']);
}

export function generationSpec(input: Omit<ValidateInput, 'bookText' | 'bookCfgHashHint' | 'strategyId' | 'paramsCanonical'> & { bookCfgHash: string }): GenerationSpecWire {
  return {
    wheel_sha256: input.wheelSha256,
    entry_point: input.entryPoint,
    env_id: input.envId,
    params_hash: input.paramsHash,
    book_cfg_hash: input.bookCfgHash,
  };
}
