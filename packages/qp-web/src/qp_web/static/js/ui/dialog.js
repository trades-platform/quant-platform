import { html, useEffect, useRef, useState } from '../lib/preact.js';

export const SHORT_STR = /^[!-~](?:[ -~]{0,62}[!-~])?$/;
const PRESET_REASONS = Object.freeze(['operator-manual', 'risk-check', 'eod', 'restart-after-fix', 'investigate']);

/**
 * Confirmation dialog (native <dialog>). Opening-door actions get a red edge, an explicit acknowledgement box and
 * never confirm on Enter. `blockedWhy` disables confirmation with a visible reason (stale evidence etc.).
 */
export function ConfirmDialog({ title, openDoor = false, ack, reason = true, blockedWhy, onConfirm, onClose, children, confirmText = '确认' }) {
  const ref = useRef(null);
  const [text, setText] = useState('');
  const [acked, setAcked] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
    return () => d?.open && d.close();
  }, []);
  const reasonOk = !reason || SHORT_STR.test(text);
  const ready = reasonOk && (!ack || acked) && !blockedWhy && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    try {
      await onConfirm(reason ? text : undefined);
    } finally {
      setBusy(false);
    }
  };
  return html`<dialog ref=${ref} class=${openDoor ? 'qp-dialog qp-open-door' : 'qp-dialog'}
      onCancel=${(e) => { e.preventDefault(); if (!busy) onClose(); }} aria-labelledby="qp-dlg-title">
    <article>
      <header><strong id="qp-dlg-title">${openDoor ? '［开门］' : ''}${title}</strong></header>
      ${children}
      ${reason ? html`<label>原因（1–64 个 ASCII 可打印字符）
        <input value=${text} maxlength="64" aria-invalid=${text === '' ? undefined : String(!reasonOk)}
          onInput=${(e) => setText(e.currentTarget.value)} onKeyDown=${(e) => openDoor && e.key === 'Enter' && e.preventDefault()} />
        <small>${text.length}/64 ${reasonOk || text === '' ? '' : '· 仅限 ASCII 可打印字符，首尾不能为空格'}</small>
        <span class="qp-chips">${PRESET_REASONS.map((r) => html`<button type="button" class="secondary outline" onClick=${() => setText(r)}>${r}</button>`)}</span>
      </label>` : null}
      ${ack ? html`<label><input type="checkbox" checked=${acked} onChange=${(e) => setAcked(e.currentTarget.checked)} /> ${ack}</label>` : null}
      ${blockedWhy ? html`<p class="qp-why" role="status">${blockedWhy}</p>` : null}
      <footer>
        <button type="button" class="secondary" disabled=${busy} onClick=${onClose} autofocus>取消</button>
        <button type="button" disabled=${!ready} aria-busy=${busy ? 'true' : undefined} onClick=${submit}>${confirmText}</button>
      </footer>
    </article>
  </dialog>`;
}

export function CliBlock({ command, note = '此操作需在主机上核对证据，Web 不提供。' }) {
  const [copied, setCopied] = useState(false);
  return html`<div class="qp-cli"><p><small>${note}</small></p><pre><code>${command}</code></pre>
    <button type="button" class="secondary outline" onClick=${async () => {
      try { await navigator.clipboard.writeText(command); setCopied(true); } catch { setCopied(false); }
    }}>${copied ? '已复制' : '复制命令'}</button></div>`;
}
