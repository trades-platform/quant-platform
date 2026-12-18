// Account onboarding (GET /api/accounts/onboard-state, POST /api/accounts/onboard). qp-web delegates both to the
// operator-configured `qp account` command; the CLI is the authority on validation, these checks only mirror it.

import { getJson, postJson } from '@/lib/api';
import { cmpDec } from '@/lib/num';
import type { MetaDoc } from '@/types/wire';

export const ACCOUNT_ID_RE = /^[a-z0-9_]{1,32}$/;
export const ENTITY_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
export const CAPITAL_E4_RE = /^[1-9][0-9]{0,18}$/;
export const INT64_MAX = '9223372036854775807';

export type OnboardAccountType = 'STOCK' | 'CREDIT';

/** M1: a CREDIT account only ever gets collateral buy/sell; margin business is never offered. */
export const BIZ_OPTIONS: Readonly<Record<OnboardAccountType, readonly string[]>> = {
  STOCK: ['BUY', 'SELL'],
  CREDIT: ['COLLATERAL_BUY', 'COLLATERAL_SELL'],
};

export const CREDIT_FAILCLOSED_TEXT =
  '托管后，若该 CREDIT 账户存在未核实负债，买入将 fail-closed（UNSUPPORTED），直到期初基线录入；本平台目前没有基线录入工具（另开 issue 跟踪），卖出不受此限。';

export interface OnboardAccount {
  readonly account_id: string;
  readonly account_type: string;
  readonly entity_id: string;
  readonly capital_cap_e4: string;
  readonly enabled_biz: readonly string[];
}

export interface OnboardAudit {
  readonly audit_id: string;
  readonly action: string;
  readonly ts_us?: string | null;
  readonly request_key?: string | null;
  readonly account_id?: string | null;
  readonly account_type?: string | null;
  readonly prev_config_sha256?: string | null;
  readonly new_config_sha256?: string | null;
  readonly rejected_field?: string | null;
}

export interface DiscoveryItem {
  readonly account_id: string;
  readonly reported_account_type?: string | null;
  readonly mapped_at_us?: string | null;
  readonly approved_by?: string | null;
}

export interface OnboardState {
  readonly disk_config_sha256: string;
  /** exec-scope fingerprint of the disk config; qp-exec reports the same value once it runs it. */
  readonly disk_exec_config_sha256?: string;
  readonly disk_accounts: readonly OnboardAccount[];
  readonly live_config_sha256: string | null;
  readonly live_accounts: readonly OnboardAccount[] | null;
  readonly pending_restart: boolean;
  readonly exec_state: string;
  readonly fee_schedule: {
    readonly schedule_id: string;
    readonly components: readonly { name: string; side: string; rate_e8: string; min_e4: string }[];
  };
  readonly gateway_discovery: {
    readonly state: 'UNOBSERVED' | 'OK' | 'ERROR';
    readonly items: readonly DiscoveryItem[];
    readonly needs_gateway_grant: readonly { account_id: string; missing_identities: readonly string[] }[];
    readonly detail?: string | null;
  };
  readonly gateway_identities: readonly string[];
  readonly accept_pending: { readonly sha256: string; readonly audit_ids: readonly string[]; readonly items: readonly OnboardAudit[] } | null;
  readonly recent_audits: readonly OnboardAudit[];
}

export type OnboardReply<T> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly http: number | null; readonly code: string; readonly field: string | null };

type Rec = Readonly<Record<string, unknown>>;
const isRec = (v: unknown): v is Rec => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === 'string' && v.length > 0 ? v : null);

function failure(http: number | null, body: unknown): { ok: false; http: number | null; code: string; field: string | null } {
  const b = isRec(body) ? body : {};
  return { ok: false, http, code: str(b['code']) ?? (http === null ? 'E_NETWORK' : `HTTP_${http}`), field: str(b['field']) };
}

export async function fetchOnboardState(signal?: AbortSignal): Promise<OnboardReply<OnboardState>> {
  const r = await getJson<Rec>('/api/accounts/onboard-state', signal);
  const result = isRec(r.body) ? r.body['result'] : undefined;
  if (r.http === 200 && isRec(result) && typeof result['disk_config_sha256'] === 'string') {
    return { ok: true, value: result as unknown as OnboardState };
  }
  return failure(r.http, r.body);
}

export interface OnboardParams {
  readonly account_id: string;
  readonly account_type: OnboardAccountType;
  readonly entity_id: string;
  readonly capital_cap_e4: string;
  readonly enabled_biz: readonly string[];
  readonly expected_fee_schedule_id: string;
  readonly fee_schedule_confirmed: true;
  readonly gateway_authorized_confirmed: true;
  readonly credit_failclosed_acknowledged?: true;
}

export interface OnboardCtx {
  readonly env: string;
  readonly execution_group: string;
  readonly db_id: string;
  readonly boot_seq: string;
}

export interface OnboardBody {
  readonly ctx: OnboardCtx | null;
  readonly request_key: string;
  readonly expected_config_sha256: string;
  readonly params: OnboardParams;
}

export interface OnboardResult {
  readonly audit_id: string;
  readonly account_id: string;
  readonly prev_config_sha256: string;
  readonly new_config_sha256: string;
  readonly idempotent: boolean;
}

export async function submitOnboard(body: OnboardBody): Promise<OnboardReply<OnboardResult>> {
  const r = await postJson('/api/accounts/onboard', body);
  const result = isRec(r.env) ? (r.env as Rec)['result'] : undefined;
  if (r.http === 200 && isRec(result) && result['ok'] === true) return { ok: true, value: result as unknown as OnboardResult };
  return failure(r.http, r.env);
}

/** `ctx` the onboarding write carries: the live instance triple, or null while qp-exec is cleanly offline. */
export function onboardCtx(meta: MetaDoc | null): OnboardCtx | null {
  const c = meta?.exec.connected;
  if (meta?.exec.state !== 'live' || !c) return null;
  return { env: c.env, execution_group: c.execution_group, db_id: c.db_id, boot_seq: c.boot_seq };
}

export interface GateInput {
  readonly meta: MetaDoc | null;
  readonly lifecycle: string | null;
  readonly writesLocked: boolean;
}

/** Why the onboarding write is refused right now, or null when it may be submitted. */
export function onboardBlockReason({ meta, lifecycle, writesLocked }: GateInput): string | null {
  if (writesLocked) return '连接状态不确定（写入锁定），请刷新页面后重试';
  if (!meta) return '等待平台状态（/api/meta）…';
  const state = meta.exec.state;
  if (state === 'live') {
    if (lifecycle === 'DRAINING' || lifecycle === 'STOPPING') return `平台停机过程中（${lifecycle}），禁止变更配置`;
    if (!meta.exec.connected) return '等待执行实例身份…';
    return null;
  }
  if (state === 'not_running' || state === 'stopped_clean') {
    const reason = meta.exec.start.reason;
    if (reason === 'LAUNCH_IN_FLIGHT') return '平台正在启动，启动完成后再审批';
    if (reason === 'IDENTITY_UNCERTAIN') return '执行实例身份不确定，禁止变更配置';
    return null;
  }
  return `执行进程状态不确定（${state}），禁止变更配置`;
}

export interface OnboardForm {
  readonly account_id: string;
  readonly account_type: OnboardAccountType | null;
  readonly entity_id: string;
  readonly capital_cap_e4: string | null;
  readonly enabled_biz: readonly string[];
  readonly fee_confirmed: boolean;
  readonly gateway_confirmed: boolean;
  readonly credit_ack: boolean;
  readonly typed: string;
}

/** First problem with the form (same rules as `qp account onboard`), or null when it may be submitted. */
export function formProblem(f: OnboardForm): string | null {
  if (!ACCOUNT_ID_RE.test(f.account_id)) return '账户 ID：1–32 位小写字母、数字或下划线';
  if (f.account_type === null) return '请人工选择账户类型（STOCK / CREDIT）';
  if (!ENTITY_ID_RE.test(f.entity_id)) return '主体 ID：字母或数字开头，1–64 位字母、数字、_ . -';
  if (f.capital_cap_e4 === null || !CAPITAL_E4_RE.test(f.capital_cap_e4) || cmpDec(f.capital_cap_e4, INT64_MAX) > 0)
    return '请填写正的资本上限';
  const allowed = BIZ_OPTIONS[f.account_type];
  if (f.enabled_biz.length === 0 || f.enabled_biz.some((b) => !allowed.includes(b))) return '请至少勾选一项允许业务';
  if (!f.fee_confirmed) return '请核对并确认费率方案';
  if (!f.gateway_confirmed) return '请确认已在网关为三个身份授权该账户';
  if (f.account_type === 'CREDIT' && !f.credit_ack) return '请确认 CREDIT 账户买入 fail-closed 的影响';
  if (f.typed !== f.account_id && f.typed !== 'ONBOARD') return '请输入账户 ID 或 ONBOARD 以确认';
  return null;
}

export function buildOnboardParams(f: OnboardForm, feeScheduleId: string): OnboardParams | null {
  if (formProblem(f) !== null || f.account_type === null || f.capital_cap_e4 === null) return null;
  return {
    account_id: f.account_id,
    account_type: f.account_type,
    entity_id: f.entity_id,
    capital_cap_e4: f.capital_cap_e4,
    enabled_biz: [...f.enabled_biz].sort(),
    expected_fee_schedule_id: feeScheduleId,
    fee_schedule_confirmed: true,
    gateway_authorized_confirmed: true,
    ...(f.account_type === 'CREDIT' ? { credit_failclosed_acknowledged: true as const } : {}),
  };
}

/** prev_config_sha256 of the newest onboarding that produced the disk config (rollback target), if any. */
export function rollbackTarget(state: OnboardState): string | null {
  const disk = state.disk_config_sha256;
  const audits = [...(state.accept_pending?.items ?? []), ...state.recent_audits];
  for (let i = audits.length - 1; i >= 0; i -= 1) {
    const a = audits[i];
    if (a && a.action === 'ONBOARD_ACCOUNT' && a.new_config_sha256 === disk && a.prev_config_sha256) return a.prev_config_sha256;
  }
  return null;
}
