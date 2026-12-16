import { html, useState } from '../lib/preact.js';
import { useView } from './context.js';
import { StatusBadge } from './status.js';
import { fmtTsUs } from '../lib/time.js';

const OP_KIND = Object.freeze({
  ACCEPTED: 'STALE', RUNNING: 'STALE', SUCCEEDED: 'OK', FAILED: 'MANUAL_HOLD', TIMED_OUT: 'UNKNOWN', INTERRUPTED: 'DISABLED',
});
const PHASES = Object.freeze({
  strat_start: ['SPAWN', 'HELLO', 'LIVE'],
  strat_stop: ['FENCE', 'CANCEL', 'VERIFY', 'CLEARED'],
  strat_restart: ['FENCE', 'CANCEL', 'VERIFY', 'SPAWN', 'LIVE'],
  strat_switch: ['FENCE', 'ABORT', 'CANCEL', 'VERIFY', 'ACTIVATE', 'SPAWN'],
  shutdown: ['DRAINING', 'STOPPING', 'STOPPED_CLEAN'],
});

export function Stepper({ op }) {
  const steps = PHASES[op.action] ?? [];
  const idx = steps.indexOf(op.phase);
  const all = idx < 0 && op.phase ? [...steps, op.phase] : steps;
  const cur = idx < 0 ? all.length - 1 : idx;
  return html`<ol class="qp-stepper">${all.map((s, i) => html`<li data-step-state=${i < cur ? 'done' : i === cur ? 'current' : 'todo'}>${s}</li>`)}</ol>`;
}

export function OpRow({ op }) {
  return html`<div class="qp-op" data-op=${op.operation_id}>
    <${StatusBadge} kind=${OP_KIND[op.state] ?? 'UNOBSERVED'} text=${op.state} />
    <strong>${op.action}</strong> <code>${op.scope_key}</code> · 受理 ${fmtTsUs(op.created_us)}
    ${op.reason ? html` · <code>${op.reason}</code>` : null}
    ${op.state === 'INTERRUPTED' ? html`<div><small>qp-exec 重启时中断。不会自动续做；如需继续请重新发起。</small></div>` : null}
    <${Stepper} op=${op} />
  </div>`;
}

/** Bottom-right dock with all active long operations (also those started from the CLI). */
export function OperationDock() {
  const ops = useView('operations?active_only=true');
  const [open, setOpen] = useState(() => globalThis.matchMedia?.('(min-width: 768px)').matches ?? true);
  const items = ops.data?.items ?? [];
  return html`<aside class="qp-dock" aria-label="进行中的长动作" data-open=${open ? 'true' : 'false'}>
    <button type="button" class="secondary" onClick=${() => setOpen(!open)} aria-expanded=${String(open)}>
      长动作 ${ops.state === 'NOT_LOADED' ? '—' : String(items.length)} ${ops.state === 'STALE' ? '（STALE）' : ''}
    </button>
    ${open ? items.map((op) => html`<${OpRow} op=${op} />`) : null}
  </aside>`;
}
