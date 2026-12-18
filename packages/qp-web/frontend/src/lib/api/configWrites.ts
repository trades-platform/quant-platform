// POST /api/config/{stage,apply,discard,revert,rollback}: audited Tier 2-D writes of qp.managed.toml, delegated by
// qp-web to `qp config`. Every request carries its own request_key (same key + same body = idempotent replay), the
// instance ctx (live triple, or null while qp-exec is cleanly offline) and the disk fingerprints it was made against.
// None of these ever restarts qp-data: making a data change live is the separate `data-restart` action.

import type { MetaDoc } from '@/types/wire';

import { getJson, postJson } from './http';

export type ConfigWriteOp = 'stage' | 'apply' | 'discard' | 'revert' | 'rollback';

export interface ConfigCtx {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: string;
}

export interface ConfigExpected {
  readonly base_sha256: string;
  readonly managed_sha256: string;
}

export interface ConfigChange {
  readonly key: string;
  readonly value: string | boolean | readonly string[];
}

export interface ConfigDiff {
  readonly key: string;
  readonly before: unknown;
  readonly after: unknown;
}

export interface ConfigWriteResult {
  readonly ok: true;
  readonly op: string;
  readonly idempotent: boolean;
  readonly audit_id: string;
  readonly seq: string;
  readonly changes?: readonly ConfigDiff[] | null;
  readonly data_config_sha256?: string | null;
  readonly exec_config_sha256?: string | null;
  readonly restart_hint?: 'data_restart' | 'exec_offline' | 'data_disabled' | null;
  readonly managed_errors?: readonly ManagedError[];
}

export interface ManagedError {
  readonly key: string | null;
  readonly code: string;
  readonly message: string;
  readonly revertable: boolean;
}

export type ConfigWriteFailure = {
  readonly ok: false;
  readonly http: number | null;
  readonly code: string;
  readonly field: string | null;
  readonly detail: string | null;
};

export type ConfigWriteReply = { readonly ok: true; readonly value: ConfigWriteResult } | ConfigWriteFailure;

type Rec = Readonly<Record<string, unknown>>;
const isRec = (v: unknown): v is Rec => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === 'string' && v.length > 0 ? v : null);

export function configWriteFailure(http: number | null, body: unknown): ConfigWriteFailure {
  const b = isRec(body) ? body : {};
  return {
    ok: false,
    http,
    code: str(b['code']) ?? (http === null ? 'E_NETWORK' : `HTTP_${http}`),
    field: str(b['field']),
    detail: str(b['detail']) ?? str(b['reason']),
  };
}

/** The ctx a config write carries: the live instance triple, or null while qp-exec is cleanly offline. */
export function configCtx(meta: MetaDoc | null): ConfigCtx | null {
  const c = meta?.exec.connected;
  if (meta?.exec.state !== 'live' || !c) return null;
  return { env: c.env, execution_group: c.execution_group, db_id: c.db_id, boot_seq: c.boot_seq };
}

/** Why a config write cannot be judged right now (qp-exec state unknown), or null. */
export function configWriteBlock(meta: MetaDoc | null, writesLocked: boolean): string | null {
  if (writesLocked) return '连接状态不确定（写入锁定），请刷新页面后重试';
  if (!meta) return '等待平台状态（/api/meta）…';
  const state = meta.exec.state;
  if (state === 'live') return meta.exec.connected ? null : '等待执行实例身份…';
  if ((state === 'not_running' || state === 'stopped_clean') && meta.exec.start.reason === null) return null;
  return `qp-exec 状态 ${state} 无法判定，暂不能写配置`;
}

export async function postConfigWrite(op: ConfigWriteOp, body: Readonly<Record<string, unknown>>): Promise<ConfigWriteReply> {
  const r = await postJson(`/api/config/${op}`, body);
  const result = isRec(r.env) ? (r.env as Rec)['result'] : undefined;
  if (r.http === 200 && isRec(result) && result['ok'] === true) {
    return { ok: true, value: result as unknown as ConfigWriteResult };
  }
  return configWriteFailure(r.http, r.env);
}

export interface ConfigFingerprints {
  readonly configured: boolean;
  readonly merged: boolean;
  readonly base_sha256: string | null;
  readonly managed_sha256: string | null;
  readonly data_config_sha256: string | null;
  readonly rollback: { readonly audit_id: string; readonly action: string } | null;
}

/** The disk fingerprints a rollback/revert must be made against (fresh `GET /api/config/state`). */
export async function fetchConfigFingerprints(signal?: AbortSignal): Promise<ConfigFingerprints | ConfigWriteFailure> {
  const st = await getJson<unknown>('/api/config/state', signal);
  if (st.http !== 200 || !isRec(st.body)) return configWriteFailure(st.http, st.body);
  if (st.body['configured'] === false) {
    return { configured: false, merged: false, base_sha256: null, managed_sha256: null, data_config_sha256: null, rollback: null };
  }
  const s = st.body['result'];
  if (!isRec(s)) return configWriteFailure(502, { code: 'E_BAD_REPLY' });
  const rb = s['rollback'];
  return {
    configured: true,
    merged: s['merged'] !== false,
    base_sha256: str(s['base_sha256']),
    managed_sha256: str(s['managed_sha256']),
    data_config_sha256: str(s['data_config_sha256']),
    rollback:
      isRec(rb) && typeof rb['audit_id'] === 'string' && typeof rb['action'] === 'string'
        ? { audit_id: rb['audit_id'], action: rb['action'] }
        : null,
  };
}

export const CONFIG_WRITE_ERROR: Readonly<Record<string, string>> = {
  E_CONFIG_UNCONFIGURED: '未启用网页配置写入（[web].config_management = "off"）',
  E_CONFLICT: '磁盘配置已被其他操作修改：已刷新，请核对后重试',
  E_STALE_CTX: '平台实例已变化：请刷新页面后重试',
  E_LIFECYCLE_LOCKED: 'qp-exec 状态无法判定或正在停机，暂不能写配置',
  E_STAGE_PENDING: '已有待生效的暂存变更：请先应用或丢弃',
  E_NO_PENDING: '没有待生效的暂存变更',
  E_PENDING_STALE: '暂存已过期（配置文件已变化）：请丢弃后重新暂存',
  E_CONFIG_KEY_FORBIDDEN: '该键不允许在网页修改（已记录审计）',
  E_CONFIG_KEY_INACTIVE: '该键在当前数据源下不生效，不能修改',
  E_INVALID_PARAMS: '取值不合规',
  E_INVALID_BODY: '请求格式不正确',
  E_NO_CHANGE: '与当前生效值相同，无需修改',
  E_MANAGED_INVALID: '覆盖文件 qp.managed.toml 无效：请先撤销出错的覆盖或回滚',
  E_MANAGED_UNPARSEABLE: '覆盖文件不是合法 TOML：只能回滚到上次应用前的备份',
  E_NOT_OVERRIDDEN: '该键没有覆盖值',
  E_ROLLBACK_CAS: '覆盖文件在上次写入后被改动过：请逐键恢复基线',
  E_BACKUP_MISSING: '找不到上次写入前的备份，无法回滚',
  E_NOTHING_TO_ROLLBACK: '没有可回滚的写入',
  E_CONFIG_INVALID: '写入后的配置无法通过 qp.toml 全量校验，已拒绝',
  E_CONFIG_INJECTION: '写入会改变其他配置键，已拒绝',
  E_CONFIG_LOCKED: '另一个配置写入正在进行（run/config.lock），请稍后重试',
  E_SCOPE_UNSUPPORTED: '只支持 data 作用域',
  E_TOOL_FAILED: '`qp config` 执行失败（见 qp-web 日志）',
  E_TOOL_OUTPUT: '`qp config` 的输出无法识别',
  E_TOOL_TIMEOUT: '`qp config` 超时：结果未知，请刷新后核对',
  E_SPAWN_FAILED: '无法启动 `qp config`',
  E_NETWORK: '无法连接 qp-web：结果未知，可用同一请求重试（幂等）',
};

export function configWriteErrorText(f: ConfigWriteFailure): string {
  const base = CONFIG_WRITE_ERROR[f.code] ?? `写入失败 · ${f.code}`;
  const extra = [f.field, f.detail].filter((x): x is string => x !== null).join(' · ');
  return extra ? `${base}（${extra}）` : base;
}

// ------------------------------------------------------------------------------------------- accept / boot refusal

export interface AcceptBody {
  readonly ctx: null;
  readonly request_key: string;
  readonly expected: { readonly upto_seq: string; readonly exec_config_sha256: string; readonly managed_exec_sha256: string };
  readonly manual: boolean;
  readonly confirm_text: string;
  readonly gateway_authorized_confirmed: boolean;
}

export interface AcceptResult {
  readonly ok: true;
  readonly idempotent: boolean;
  readonly audit_id: string;
  readonly kind: 'CHANGES' | 'MANUAL_EDIT' | string;
  readonly accepted_upto_seq: string;
}

export type AcceptReply = { readonly ok: true; readonly value: AcceptResult } | ConfigWriteFailure;

/** POST /api/config/accept (only with [web].config_management = "web_accept"; qp-exec must be stopped). */
export async function postConfigAccept(body: AcceptBody): Promise<AcceptReply> {
  const r = await postJson('/api/config/accept', body);
  const result = isRec(r.env) ? (r.env as Rec)['result'] : undefined;
  if (r.http === 200 && isRec(result) && result['ok'] === true) return { ok: true, value: result as unknown as AcceptResult };
  return configWriteFailure(r.http, r.env);
}

export interface BootRefusal {
  readonly code: string;
  readonly reason: string;
  readonly details: readonly Readonly<Record<string, unknown>>[];
  readonly exec_config_sha256: string | null;
  readonly launch_key: string | null;
  readonly pid: string | null;
  readonly ts_us: string | null;
}

/** GET /api/config/boot-refusal: why the last qp-exec start was refused (null: no current refusal). */
export async function fetchBootRefusal(signal?: AbortSignal): Promise<BootRefusal | null> {
  const r = await getJson<unknown>('/api/config/boot-refusal', signal);
  if (r.http !== 200 || !isRec(r.body)) return null;
  const rec = r.body['refusal'];
  if (!isRec(rec) || typeof rec['code'] !== 'string') return null;
  return {
    code: rec['code'],
    reason: typeof rec['reason'] === 'string' ? rec['reason'] : '',
    details: Array.isArray(rec['details']) ? (rec['details'].filter(isRec) as Readonly<Record<string, unknown>>[]) : [],
    exec_config_sha256: str(rec['exec_config_sha256']),
    launch_key: str(rec['launch_key']),
    pid: str(rec['pid']),
    ts_us: str(rec['ts_us']),
  };
}

export const ACCEPT_ERROR: Readonly<Record<string, string>> = {
  E_EXEC_RUNNING: 'qp-exec 仍在运行：请先停机（排空）到 STOPPED_CLEAN 后再接受',
  E_START_BLOCKED: '有一次启动尝试正在进行，暂不能接受',
  E_CONFIRM_TEXT: '确认文本不符',
  E_MANUAL_REQUIRED: '覆盖文件被手工修改：须勾选“接受手工修改”',
  E_NOTHING_TO_ACCEPT: '没有待接受的变更',
  E_ACCEPT_TERMINAL_ONLY: '此项接受只能在终端完成（qp up --accept-config）',
  E_NOT_FOUND: '未启用网页接受（[web].config_management 须为 "web_accept"）',
};

export function acceptErrorText(f: ConfigWriteFailure): string {
  const base = ACCEPT_ERROR[f.code] ?? CONFIG_WRITE_ERROR[f.code] ?? `接受失败 · ${f.code}`;
  return f.detail ? `${base}（${f.detail}）` : base;
}
