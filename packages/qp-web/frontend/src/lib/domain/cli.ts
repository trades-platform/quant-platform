// CLI command templates for CLI-only actions, matching the `qp admin` parser.
// Only identifiers and versions are filled in; reason and evidence remain quoted placeholders.

import type { DecStr, VerStr } from '@/lib/num';

const REASON = '"<reason>"';
const EVIDENCE = '"<evidence-file>"';

export const CLI_STATUS = 'qp admin status';

/** scope_key -> `--scope KIND [--target REST]` (GLOBAL / ACCOUNT:a / STRATEGY:s / BOOK:s:b). */
export function cliScopeArgs(scopeKey: string): string {
  if (scopeKey === 'GLOBAL') return '--scope GLOBAL';
  const i = scopeKey.indexOf(':');
  if (i < 0) return `--scope ${scopeKey}`;
  return `--scope ${scopeKey.slice(0, i)} --target ${scopeKey.slice(i + 1)}`;
}

export interface CliBarrierInput {
  readonly scope_level: 'ACCOUNT' | 'SYMBOL';
  readonly account_id: string;
  readonly symbol: string | null;
  readonly barrier_id: DecStr | string;
  readonly state_ver: VerStr | string;
}

export function cliBarrierClose(barrier: CliBarrierInput): string {
  const base = `--account ${barrier.account_id}`;
  const head =
    barrier.scope_level === 'SYMBOL'
      ? `qp admin unfreeze ${base} --symbol ${barrier.symbol ?? ''}`
      : `qp admin barrier-close ${base}`;
  return `${head} --barrier-id ${barrier.barrier_id} --barrier-ver ${barrier.state_ver} --evidence ${EVIDENCE} --reason ${REASON}`;
}

export interface CliResumeInput {
  readonly pause_id: string;
  readonly pause_ver: VerStr | string;
  readonly kind: string;
  readonly verify_audit_id?: DecStr | string | null | undefined;
  readonly scope_key: string;
}

export function cliResume(pause: CliResumeInput): string {
  const audit =
    pause.verify_audit_id === null || pause.verify_audit_id === undefined
      ? ''
      : ` --verify-audit-id ${pause.verify_audit_id}`;
  return `qp admin resume --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --kind ${pause.kind}${audit} ${cliScopeArgs(pause.scope_key)} --reason ${REASON}`;
}

export interface CliShutdownVerifyInput {
  readonly pause_id: string;
  readonly pause_ver: VerStr | string;
}

export function cliShutdownVerify(pause: CliShutdownVerifyInput): string {
  return `qp admin shutdown-verify --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --reason ${REASON}`;
}
