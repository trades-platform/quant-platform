// CLI command templates for CLI-only actions. Only identifiers and versions are filled in; reason and evidence
// stay as placeholders the operator must edit. (Templates are validated against the CLI parser once it exists.)
export function cliBarrierClose(barrier) {
  const cmd = barrier.scope_level === 'SYMBOL' ? 'unfreeze' : 'barrier-close';
  return `qp ctl ${cmd} --barrier-id ${barrier.barrier_id} --state-ver ${barrier.state_ver} --evidence <证据文件路径> --reason <原因>`;
}

export function cliResume(pause) {
  return `qp ctl resume --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --scope ${pause.scope_key} --reason <原因>`;
}

export function cliShutdownVerify(pause) {
  return `qp ctl shutdown-verify --pause-id ${pause.pause_id} --pause-ver ${pause.pause_ver} --reason <原因>`;
}
