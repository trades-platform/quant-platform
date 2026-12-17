// Serial last-run restore for /strategies: one Tier A confirmation, N request keys frozen at review time,
// strictly one strat_start at a time, stop at the first non-success and report an exact k/n summary.

import { errorText, freezeEnvelope, type FrozenEnvelope, type SubmitWriteResult } from '@/lib/writes';
import { runSerialRestore, type RestoreProgressRow, type RestoreStartResult } from '@/lib/domain';
import { getJson, viewKey, viewPath, type FetchLike } from '@/lib/api';
import type { VerStr } from '@/lib/num';
import type { StrategyCatalogItem, ViewEnvelope, WriteContext, LongOperationRow } from '@/types/wire';

export interface RestoreItem {
  readonly strategy_id: string;
  readonly generation: VerStr;
  readonly desired_ver: VerStr;
  readonly prev_exit: string | null;
}

export interface StratStartParams {
  readonly strategy_id: string;
  readonly generation: VerStr;
  readonly expected_desired_ver: VerStr;
}

/** Candidates (already filtered by lastRunCandidates) → restore items; rows lacking a pin are reported, never guessed. */
export function toRestoreItems(candidates: readonly StrategyCatalogItem[]): {
  readonly items: RestoreItem[];
  readonly unpinned: string[];
} {
  const items: RestoreItem[] = [];
  const unpinned: string[] = [];
  for (const c of candidates) {
    if (c.active_generation === null || c.desired_ver === undefined) {
      unpinned.push(c.strategy_id);
      continue;
    }
    items.push({
      strategy_id: c.strategy_id,
      generation: c.active_generation,
      desired_ver: c.desired_ver,
      prev_exit: c.last_run?.prev_exit ?? null,
    });
  }
  return { items, unpinned };
}

export function startEnvelope(item: RestoreItem, ctx: WriteContext): FrozenEnvelope<StratStartParams> {
  return freezeEnvelope<StratStartParams>({
    route: 'strat-start',
    ctx,
    scopeKey: `STRATEGY:${item.strategy_id}`,
    params: {
      strategy_id: item.strategy_id,
      generation: item.generation,
      expected_desired_ver: item.desired_ver,
    },
  });
}

/** Interpret a strat_start submission: only an EXECUTED reply carrying an operation_id counts as accepted. */
export function startOutcome(res: SubmitWriteResult): RestoreStartResult {
  if (res.outcome === 'EXECUTED') {
    const env = res.env;
    const result = env && 'result' in env ? (env.result as { operation_id?: unknown } | null) : null;
    const opId = result && typeof result.operation_id === 'string' ? result.operation_id : null;
    return opId === null ? { ok: false, reason: '已受理但缺少 operation_id' } : { ok: true, operation_id: opId };
  }
  if (res.outcome === 'UNKNOWN') {
    return { ok: false, reason: `UNKNOWN（可能已送达/可能已生效 · ${res.receipt.code ?? '无应答'} · 请查回执）` };
  }
  const code = res.receipt.code ?? 'REJECTED';
  return { ok: false, reason: `${code} · ${errorText(code)}` };
}

export const TERMINAL_OP_STATES: ReadonlySet<string> = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED']);

export interface WaitOperationOptions {
  readonly fetchImpl?: FetchLike;
  readonly intervalMs?: number;
  readonly timeoutMs?: number;
  readonly sleep?: (ms: number) => Promise<void>;
  readonly shouldAbort?: () => boolean;
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Poll the `operation` view (read-through GET) until the long action reaches a terminal state. */
export async function waitOperation(operationId: string, opts: WaitOperationOptions = {}): Promise<string> {
  const { fetchImpl = fetch, intervalMs = 1000, timeoutMs = 180_000, sleep = defaultSleep, shouldAbort = () => false } = opts;
  const path = viewPath(viewKey('operation', { operation_id: operationId }));
  for (let waited = 0; waited <= timeoutMs; waited += intervalMs) {
    if (shouldAbort()) return 'PAGE_CLOSED';
    const r = await getJson<ViewEnvelope<LongOperationRow>>(path, undefined, fetchImpl);
    const st = r.http === 200 ? r.body?.data?.state : undefined;
    if (typeof st === 'string' && TERMINAL_OP_STATES.has(st)) return st;
    await sleep(intervalMs);
  }
  return 'TIMED_OUT_WAITING';
}

export interface SerialRestoreDeps {
  /** Live re-check right before each send; a non-null reason fails that item unsent and stops the run. */
  readonly preflight: (env: FrozenEnvelope<StratStartParams>) => string | null;
  readonly submit: (env: FrozenEnvelope<StratStartParams>) => Promise<SubmitWriteResult>;
  readonly wait: (operationId: string) => Promise<string>;
  readonly onUpdate: (rows: readonly RestoreProgressRow<RestoreItem>[]) => void;
  readonly shouldStop: () => boolean;
}

/** Run the frozen envelopes strictly in order; envelope i is sent only after operation i-1 SUCCEEDED. */
export function executeSerialRestore(
  items: readonly RestoreItem[],
  envelopes: readonly FrozenEnvelope<StratStartParams>[],
  deps: SerialRestoreDeps,
): Promise<RestoreProgressRow<RestoreItem>[]> {
  return runSerialRestore(items, {
    start: async (row) => {
      const env = envelopes[items.indexOf(row.row)];
      if (!env) return { ok: false, reason: '缺少已冻结的请求' };
      const blocked = deps.preflight(env);
      if (blocked !== null) return { ok: false, reason: blocked };
      return startOutcome(await deps.submit(env));
    },
    waitOperation: deps.wait,
    onUpdate: deps.onUpdate,
    shouldStop: deps.shouldStop,
  });
}

export interface RestoreSummary {
  readonly text: string;
  readonly tone: 'progress' | 'ok' | 'failed' | 'stopped';
}

/**
 * Exact operator summary. A partial run is never reported as a successful restore:
 * `已完成 k/n · 第 i 项失败 · 尚未发送 m 项`.
 */
export function restoreSummary(rows: readonly Pick<RestoreProgressRow<RestoreItem>, 'state'>[]): RestoreSummary {
  const n = rows.length;
  const k = rows.filter((r) => r.state === 'SUCCEEDED').length;
  const failedAt = rows.findIndex((r) => r.state === 'FAILED');
  const notSent = rows.filter((r) => r.state === 'SKIPPED' || r.state === 'PENDING').length;
  const active = rows.findIndex((r) => r.state === 'SENDING' || r.state === 'WAITING');
  if (failedAt >= 0) {
    return { text: `已完成 ${k}/${n} · 第 ${failedAt + 1} 项失败 · 尚未发送 ${notSent} 项`, tone: 'failed' };
  }
  if (active >= 0) {
    return { text: `进行中 · 已完成 ${k}/${n} · 正在处理第 ${active + 1} 项 · 尚未发送 ${notSent} 项`, tone: 'progress' };
  }
  if (k === n) return { text: `已完成 ${k}/${n} · 全部 strat_start 长动作 SUCCEEDED`, tone: 'ok' };
  return { text: `已完成 ${k}/${n} · 已按操作员要求停止 · 尚未发送 ${notSent} 项`, tone: 'stopped' };
}

