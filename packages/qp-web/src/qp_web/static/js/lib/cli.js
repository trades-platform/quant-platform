// CLI command templates for CLI-only actions, matching the `qp admin` parser. Only identifiers and versions are
// filled in; reason and evidence stay as quoted placeholders the operator must edit before running.
const REASON = '"<reason>"';
const EVIDENCE = '"<evidence-file>"';

export const CLI_STATUS = 'qp admin status';

/** scope_key -> `--scope KIND [--target REST]` (GLOBAL / ACCOUNT:a / STRATEGY:s / BOOK:s:b). */
export function cliScopeArgs(scopeKey) {
  if (scopeKey === 'GLOBAL') return '--scope GLOBAL';
  const i = scopeKey.indexOf(':');
  return `--scope ${scopeKey.slice(0, i)} --target ${scopeKey.slice(i + 1)}`;
}

export function cliBarrierClose(barrier) {
  const base = `--account ${barrier.account_id}`;
  const head = barrier.scope_level === 'SYMBOL'
    ? `qp admin unfreeze ${base} --symbol ${barrier.symbol}`
    : `qp admin barrier-close ${base}`;
  return `${head} --barrier-id ${barrier.barrier_id} --barrier-ver ${barrier.state_ver} --evidence ${EVIDENCE} --reason ${REASON}`;
}

export function cliResume(pause) {
  const audit = pause.verify_audit_id === null || pause.verify_audit_id === undefined ? '' : ` --verify-audit-id ${pause.verify_audit_id}`;
  return `qp admin resume --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --kind ${pause.kind}${audit} ${cliScopeArgs(pause.scope_key)} --reason ${REASON}`;
}

export function cliShutdownVerify(pause) {
  return `qp admin shutdown-verify --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --reason ${REASON}`;
}
