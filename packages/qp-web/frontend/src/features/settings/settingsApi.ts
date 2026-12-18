// Tier 1 qp-web settings (GET/POST /api/web/settings) and the read-only platform config overview
// (GET /api/config/schema, GET /api/config/state). qp-web delegates the overview to `qp config` and is the
// authority on settings validation; the checks here only mirror it so the form can explain a refusal early.

import {
  BAR_PERIODS,
  BARS_COUNT_MAX,
  DATA_ADJUST_MODES,
  getJson,
  settingsFailure,
  type SettingsFailure,
  type ConfigDiff,
  type ManagedError,
  type SettingsReply,
  type WebSettings,
} from '@/lib/api';
import { cmpDec } from '@/lib/num';

export { fetchWebSettings, saveWebSettings, type WebSettings, type WebSettingsDoc } from '@/lib/api';

export const SYMBOL_RE = /^[0-9]{6}\.(SH|SZ)$/;
export const COUNT_RE = /^[1-9][0-9]{0,2}$/;
export const GATEWAY_URL_MAX = 512;
export const EXPLORER_SYMBOLS_MAX = 50;

export type Reply<T> = SettingsReply<T>;
export type Failure = SettingsFailure;
const failure = settingsFailure;

type Rec = Readonly<Record<string, unknown>>;
const isRec = (v: unknown): v is Rec => v !== null && typeof v === 'object' && !Array.isArray(v);

// ------------------------------------------------------------------------------------------- settings form

export interface SettingsForm {
  readonly gateway_url: string;
  readonly bars_default_count: string;
  readonly bars_default_period: string;
  readonly bars_default_adjust: string;
  readonly explorer_symbols: string;
}

export function toForm(s: WebSettings): SettingsForm {
  return {
    gateway_url: s.gateway_url ?? '',
    bars_default_count: s.bars_default_count ?? '',
    bars_default_period: s.bars_default_period ?? '',
    bars_default_adjust: s.bars_default_adjust ?? '',
    explorer_symbols: s.explorer_symbols.join('\n'),
  };
}

/** Symbols as typed (comma / whitespace separated), upper-cased and de-duplicated in order. */
export function splitSymbols(text: string): string[] {
  const out: string[] = [];
  for (const raw of text.split(/[\s,，]+/)) {
    const s = raw.trim().toUpperCase();
    if (s && !out.includes(s)) out.push(s);
  }
  return out;
}

function hasControlOrSpace(text: string): boolean {
  for (const ch of text) {
    const c = ch.codePointAt(0) ?? 0;
    if (c < 0x20 || (c >= 0x7f && c <= 0x9f) || /\s/.test(ch)) return true;
  }
  return false;
}

/** Mirror of qp-web's gateway_url check; null when acceptable. */
export function gatewayUrlProblem(text: string): string | null {
  if (text.length > GATEWAY_URL_MAX) return `链接不能超过 ${GATEWAY_URL_MAX} 个字符`;
  if (hasControlOrSpace(text)) return '链接不能包含空白或控制字符';
  let u: URL;
  try {
    u = new URL(text);
  } catch {
    return '链接格式不正确（需 http:// 或 https:// 开头的完整地址）';
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return '只允许 http / https 链接';
  if (!u.hostname) return '链接缺少主机名';
  if (u.username || u.password) return '链接不能内嵌用户名或密码';
  return null;
}

export type FormResult =
  | { readonly settings: WebSettings }
  | { readonly problem: string; readonly field: keyof SettingsForm };

/** Form -> settings document, or the first problem (same rules as qp-web). */
export function formToSettings(f: SettingsForm): FormResult {
  const url = f.gateway_url.trim();
  if (url) {
    const p = gatewayUrlProblem(url);
    if (p) return { problem: p, field: 'gateway_url' };
  }
  const count = f.bars_default_count.trim();
  if (count && (!COUNT_RE.test(count) || cmpDec(count, BARS_COUNT_MAX) > 0)) {
    return { problem: `默认条数应为 1–${BARS_COUNT_MAX} 的整数，或留空`, field: 'bars_default_count' };
  }
  const period = BAR_PERIODS.find((p) => p === f.bars_default_period) ?? null;
  if (f.bars_default_period && period === null) return { problem: '周期不合法', field: 'bars_default_period' };
  const adjust = DATA_ADJUST_MODES.find((m) => m === f.bars_default_adjust) ?? null;
  if (f.bars_default_adjust && adjust === null) return { problem: '复权方式不合法', field: 'bars_default_adjust' };
  const symbols = splitSymbols(f.explorer_symbols);
  const bad = symbols.find((s) => !SYMBOL_RE.test(s));
  if (bad !== undefined) return { problem: `标的格式不正确：${bad}（6 位代码加 .SH / .SZ）`, field: 'explorer_symbols' };
  if (symbols.length > EXPLORER_SYMBOLS_MAX) return { problem: `常用标的最多 ${EXPLORER_SYMBOLS_MAX} 个`, field: 'explorer_symbols' };
  return {
    settings: {
      gateway_url: url || null,
      bars_default_count: count || null,
      bars_default_period: period,
      bars_default_adjust: adjust,
      explorer_symbols: symbols,
    },
  };
}

// ------------------------------------------------------------------------------------------- config overview

export type Tier = '1' | '2-D' | '2-X' | '3';

export interface LockInfo {
  readonly code: string;
  readonly reason: string;
}

export interface SchemaKey {
  readonly name: string;
  readonly key: string;
  readonly type: string;
  readonly tier: Tier;
  readonly scope: string;
  readonly web_writable: boolean;
  readonly constraints: Rec | null;
  readonly default: unknown;
  readonly secret_ref: boolean;
  readonly redacted: boolean;
  readonly not_enforced_by_exec: boolean;
  readonly note: string | null;
  readonly lock: LockInfo | null;
  readonly lock_otherwise?: LockInfo | null;
  readonly cli_command: string;
}

export interface SchemaSection {
  readonly path: string;
  readonly header: string;
  readonly scope: string;
  readonly array: boolean;
  readonly index_key: string | null;
  readonly active_when: Readonly<Record<string, string>> | null;
  readonly keys: readonly SchemaKey[];
}

export interface ConfigSchema {
  readonly schema_ver: string;
  readonly sections: readonly SchemaSection[];
  readonly managed_keys?: readonly ManagedKeyDef[];
}

export interface StateKey {
  readonly key: string;
  readonly schema_key: string;
  readonly section: string;
  readonly index: string | null;
  readonly tier: Tier;
  readonly scope: string;
  readonly base_value: unknown;
  readonly managed_value: unknown;
  readonly effective_value: unknown;
  readonly running_value?: unknown;
  readonly explicit: boolean;
  readonly redacted: boolean;
  readonly inactive: boolean;
  readonly inactive_reason: string | null;
  readonly managed_status?: ManagedStatus | null;
  readonly web_writable?: boolean;
  /** Overlay key to stage/revert (keyed overrides: `exec.account_overrides.<id>.capital_cap_e4`, ...). */
  readonly managed_key?: string | null;
  readonly managed_kind?: ManagedKindInfo | null;
}

export interface ManagedKindInfo {
  readonly kind: 'symbols' | 'int' | 'bool' | 'names' | 'days' | 'hms' | 'day' | 'enum';
  readonly min: string;
  readonly max: string;
  readonly choices: readonly string[];
  readonly scope: 'data' | 'exec';
}

export interface AcceptChange {
  readonly audit_id: string;
  readonly seq?: string | null;
  readonly action: string;
  readonly scope?: string | null;
  readonly log: string;
  readonly ts_us?: string;
  readonly os_user?: string;
  readonly account_id?: string | null;
  readonly account_type?: string | null;
  readonly entity_id?: string | null;
  readonly capital_cap_e4?: string | null;
  readonly enabled_biz?: readonly string[] | null;
  readonly key?: string | null;
  readonly changes?: readonly ConfigDiff[] | null;
}

export interface AcceptState {
  readonly required: boolean;
  readonly code: 'E_CONFIG_UNACCEPTED' | 'E_CONFIG_MANAGED_EDITED' | null;
  readonly upto_seq: string;
  readonly accepted_upto_seq: string;
  readonly managed_edited: boolean;
  readonly managed_exec_sha256: string;
  readonly accepted_managed_exec_sha256: string;
  readonly exec_config_sha256: string | null;
  readonly accepted_exec_config_sha256: string | null;
  readonly includes_onboarding: boolean;
  readonly snapshot: { readonly origin: string; readonly kind: string; readonly audit_id: string; readonly ts_us: string } | null;
  readonly pending: readonly AcceptChange[];
}

export type ManagedStatus = 'active' | 'inactive' | 'error' | 'unmerged';

export interface ManagedEntry {
  readonly key: string;
  readonly value: unknown;
  readonly status: ManagedStatus;
}

export interface PendingChange {
  readonly audit_id: string;
  readonly seq: string;
  readonly scope: string;
  readonly diff: readonly ConfigDiff[];
  readonly base_sha256: string;
  readonly managed_sha256: string;
  readonly preview_data_config_sha256: string | null;
  readonly ts_us: string;
  readonly os_user: string;
}

export interface RollbackCandidate {
  readonly audit_id: string;
  readonly action: string;
  readonly ts_us: string;
  readonly key: string | null;
  readonly changes: readonly ConfigDiff[] | null;
}

export interface ManagedKeyDef {
  readonly key: string;
  readonly kind: 'symbols' | 'int';
  readonly min: string;
  readonly max: string;
  readonly active_when: Readonly<Record<string, string>> | null;
}

export interface ConfigState {
  readonly schema_ver: string;
  readonly config_management: string;
  readonly env: string;
  readonly execution_group: string;
  readonly data_source: string;
  readonly base_sha256: string;
  readonly managed_sha256: string;
  readonly exec_config_sha256: string;
  readonly managed_exec_sha256: string;
  readonly data_config_sha256: string | null;
  readonly managed_file: { readonly present: boolean; readonly applied: boolean; readonly schema_ver?: unknown };
  readonly merged?: boolean;
  readonly data_enabled?: boolean;
  readonly managed_errors?: readonly ManagedError[];
  readonly managed_entries?: readonly ManagedEntry[];
  readonly pending?: PendingChange | null;
  readonly rollback?: RollbackCandidate | null;
  readonly rollback_exec?: RollbackCandidate | null;
  readonly accept?: AcceptState;
  readonly warnings: readonly string[];
  readonly keys: readonly StateKey[];
  readonly running?: {
    readonly exec_state: string;
    readonly config_sha256: string | null;
    readonly pending_restart: boolean;
    readonly data_config_sha256: string | null;
    readonly data_pending_restart: boolean;
  };
}

export interface LiveAccount {
  readonly account_id: string;
  readonly account_type: string;
  readonly entity_id: string;
  readonly capital_cap_e4: string;
  readonly enabled_biz: readonly string[];
}

export interface DegradedState {
  readonly env: string;
  readonly execution_group: string;
  readonly exec_state: string;
  readonly gateway_url: string | null;
  readonly account_onboarding: boolean;
  readonly platform_config: {
    readonly config_sha256: string;
    readonly accounts: readonly LiveAccount[];
    readonly enabled_algos: readonly string[];
    readonly max_legs: string;
    readonly max_strategies: string;
  } | null;
  readonly data_config_sha256: string | null;
}

export type Overview =
  | { readonly kind: 'full'; readonly schema: ConfigSchema; readonly state: ConfigState }
  | { readonly kind: 'degraded'; readonly degraded: DegradedState };

/** `state` first; the schema is (re)fetched only when the cached one has another schema_ver. */
export async function fetchOverview(cached: ConfigSchema | null, signal?: AbortSignal): Promise<Reply<Overview>> {
  const st = await getJson<unknown>('/api/config/state', signal);
  if (st.http !== 200 || !isRec(st.body)) return failure(st.http, st.body);
  if (st.body['configured'] === false) {
    const d = st.body['degraded'];
    return isRec(d) ? { ok: true, value: { kind: 'degraded', degraded: d as unknown as DegradedState } } : failure(502, { code: 'E_BAD_REPLY' });
  }
  const state = st.body['result'];
  if (!isRec(state) || !Array.isArray(state['keys'])) return failure(502, { code: 'E_BAD_REPLY' });
  const typed = state as unknown as ConfigState;
  let schema = cached && cached.schema_ver === typed.schema_ver ? cached : null;
  if (!schema) {
    const sc = await getJson<unknown>('/api/config/schema', signal);
    const s = isRec(sc.body) ? sc.body['schema'] : undefined;
    if (sc.http !== 200 || !isRec(s) || !Array.isArray(s['sections'])) return failure(sc.http, sc.body);
    schema = s as unknown as ConfigSchema;
  }
  return { ok: true, value: { kind: 'full', schema, state: typed } };
}

export interface OverviewRow {
  readonly state: StateKey;
  readonly def: SchemaKey | null;
}

export interface OverviewGroup {
  readonly section: SchemaSection;
  readonly rows: readonly OverviewRow[];
}

/** State rows grouped by schema section (schema order), each joined with its schema key. */
export function groupOverview(schema: ConfigSchema, state: ConfigState): OverviewGroup[] {
  const defs = new Map<string, SchemaKey>();
  for (const sec of schema.sections) for (const k of sec.keys) defs.set(k.key, k);
  return schema.sections.map((section) => ({
    section,
    rows: state.keys.filter((k) => k.section === section.path).map((k) => ({ state: k, def: defs.get(k.schema_key) ?? null })),
  }));
}

/** Display text of a config value: scalars verbatim, lists comma-joined, tables as compact key=value runs. */
export function fmtValue(v: unknown): string {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'string') return v === '' ? '""' : v;
  if (typeof v === 'boolean') return v ? 'true' : 'false';
  if (Array.isArray(v)) return v.length === 0 ? '[]' : v.map((x) => fmtValue(x)).join(', ');
  if (isRec(v)) {
    return `{${Object.entries(v)
      .map(([k, x]) => `${k}=${fmtValue(x)}`)
      .join(' ')}}`;
  }
  return typeof v === 'number' || typeof v === 'bigint' ? `${v}` : '—';
}

export const NOT_ENFORCED_TEXT = 'qp-exec 未强制';

export const LOCK_TEXT: Readonly<Record<string, string>> = {
  LIVE_SWITCH: '决定是否实盘；网页不得切换',
  LIVE_CLOCK: '实盘交易日取自时钟与日历',
  IDENTITY: '身份或命名空间根（网关身份、账户互锁主体）',
  INDEX_KEY: '数组索引键；增删条目请直接编辑 qp.toml',
  TOPOLOGY: '部署拓扑（路径、端口、实例根）',
  CODE_ENTRY: '该值会被导入或执行',
  SAFETY_SWITCH: '安全开关',
  NOT_ENFORCED: 'qp-exec 并未强制该值；开放即虚假的控制',
  CONTRACT: '部署者的合同或数据契约承诺',
  OUTBOUND: '交易数据或告警的外发目标',
  SECRET: '秘钥引用；秘钥值在 secrets.toml 中，网页链路从不读取',
  SOURCE_SWITCH: '切换数据源依赖完整的网关与秘钥配置；缺项会让 qp-data 反复重启',
  REFRESH_DEFECT: '运行中的客户端尚不能刷新日历',
  CHANNEL_SECURITY: '传输通道安全',
  TRUST_ROOT: '传输信任根或密钥材料',
  WEB_PRIVILEGE: '扩大网页权限；只能在终端修改',
  SUPPLY_CHAIN: '策略环境供应链策略',
};

export const TIER_TEXT: Readonly<Record<string, string>> = {
  '1': 'Tier 1 · qp-web 自有，即时生效',
  '2-D': 'Tier 2-D · 写入 qp.managed.toml 后重启 qp-data 生效（可在本页「数据配置」修改）',
  '2-X': 'Tier 2-X · 写盘并接受后重启 qp-exec 生效（网页写入尚未开放）',
  '3': 'Tier 3 · 网页只读，仅能在终端修改',
};

// ------------------------------------------------------------------------------------------- Tier 2-D editor

export interface DataKeySpec {
  readonly key: string;
  readonly label: string;
  readonly kind: 'symbols' | 'int';
  readonly min: string;
  readonly max: string;
  readonly unit?: string;
}

/** The web-writable (Tier 2-D) keys, mirrored from `qp config schema` (`managed_keys`); qp config is the authority. */
export const DATA_KEYS: readonly DataKeySpec[] = [
  { key: 'data.symbols', label: '订阅标的（SIGNAL）', kind: 'symbols', min: '0', max: '500' },
  { key: 'data.allowed_lateness_ms', label: '允许迟到', kind: 'int', min: '0', max: '10000', unit: 'ms' },
  { key: 'data.qmt.max_symbols_per_call', label: 'QMT 单次订阅标的数', kind: 'int', min: '1', max: '500' },
  { key: 'data.tickflow.final_lag_ms', label: 'TickFlow 收盘定稿延迟', kind: 'int', min: '0', max: '3600000', unit: 'ms' },
];

const INT_RE = /^(0|[1-9][0-9]{0,18})$/;

export function valueText(spec: DataKeySpec, v: unknown): string {
  if (spec.kind === 'symbols') return Array.isArray(v) ? v.filter((s): s is string => typeof s === 'string').join('\n') : '';
  return typeof v === 'string' || typeof v === 'number' ? `${v}` : '';
}

export type DataChange =
  | { readonly change: { readonly key: string; readonly value: string | boolean | readonly string[] } }
  | { readonly problem: string }
  | null;

/** One editor field -> a stage change, a problem, or null when it equals the effective value. */
export function dataChange(spec: DataKeySpec, text: string, effective: unknown): DataChange {
  if (spec.kind === 'symbols') {
    const symbols = splitSymbols(text);
    const bad = symbols.find((s) => !SYMBOL_RE.test(s));
    if (bad !== undefined) return { problem: `${spec.label}：标的格式不正确 ${bad}（6 位代码加 .SH / .SZ）` };
    if (cmpDec(`${symbols.length}`, spec.max) > 0) return { problem: `${spec.label}：最多 ${spec.max} 个` };
    const cur = Array.isArray(effective) ? effective : [];
    if (cur.length === symbols.length && cur.every((s, i) => s === symbols[i])) return null;
    return { change: { key: spec.key, value: symbols } };
  }
  const t = text.trim();
  if (!INT_RE.test(t) || cmpDec(t, spec.min) < 0 || cmpDec(t, spec.max) > 0) {
    return { problem: `${spec.label}：应为 ${spec.min}–${spec.max} 的整数` };
  }
  if (valueText(spec, effective) === t) return null;
  return { change: { key: spec.key, value: t } };
}

// ------------------------------------------------------------------------------------------- Tier 2-X editor

/** Display / edit text of an overlay value of `kind`. */
export function kindText(kind: ManagedKindInfo['kind'], v: unknown): string {
  if (kind === 'symbols' || kind === 'names' || kind === 'days') {
    return Array.isArray(v) ? v.filter((s): s is string => typeof s === 'string').join('\n') : '';
  }
  if (typeof v === 'boolean') return v ? 'true' : 'false';
  return typeof v === 'string' || typeof v === 'number' ? `${v}` : '';
}

const NAME_RE = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
const DAY_RE = /^[0-9]{8}$/;
const HMS_RE = /^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$/;

/**
 * One generic editor field -> a stage change (wire value), a problem, or null when unchanged. An untouched field is
 * never validated: optional keys without a value (e.g. `ref_px_e4`, an empty `sim.calendar`) must not block staging
 * the other rows.
 */
export function kindChange(key: string, info: ManagedKindInfo, text: string, effective: unknown): DataChange {
  const cur = kindText(info.kind, effective);
  if (info.kind === 'symbols' || info.kind === 'names' || info.kind === 'days') {
    const items: string[] = [];
    for (const raw of text.split(/[\s,，]+/)) {
      const t = info.kind === 'symbols' ? raw.trim().toUpperCase() : raw.trim();
      if (t && !items.includes(t)) items.push(t);
    }
    if (items.join('\n') === cur) return null;
    const re = info.kind === 'symbols' ? SYMBOL_RE : info.kind === 'names' ? NAME_RE : DAY_RE;
    const bad = items.find((s) => !re.test(s));
    if (bad !== undefined) return { problem: `${key}：取值不合规 ${bad}` };
    if (cmpDec(`${items.length}`, info.min) < 0 || cmpDec(`${items.length}`, info.max) > 0) {
      return { problem: `${key}：需要 ${info.min}–${info.max} 项` };
    }
    return { change: { key, value: items } };
  }
  const t = text.trim();
  if (t === cur) return null;
  if (info.kind === 'bool') {
    if (t !== 'true' && t !== 'false') return { problem: `${key}：应为 true 或 false` };
    return { change: { key, value: t === 'true' } };
  }
  if (info.kind === 'int') {
    if (!INT_RE.test(t) || cmpDec(t, info.min) < 0 || cmpDec(t, info.max) > 0) {
      return { problem: `${key}：应为 ${info.min}–${info.max} 的整数` };
    }
  } else if (info.kind === 'hms' && !HMS_RE.test(t)) {
    return { problem: `${key}：应为 HH:MM:SS` };
  } else if (info.kind === 'day' && !DAY_RE.test(t)) {
    return { problem: `${key}：应为 YYYYMMDD` };
  } else if (info.kind === 'enum' && !info.choices.includes(t)) {
    return { problem: `${key}：应为 ${info.choices.join(' / ')}` };
  }
  return { change: { key, value: t } };
}
