import { html } from '../lib/preact.js';
import { fmtAgeMs } from '../lib/time.js';
import { L2_STATE_LABELS, envKind } from '../lib/status-kinds.js';
import { DENSITIES, THEMES } from '../lib/theme.js';
import { Placeholder, StatusBadge } from './status.js';

const DENSITY_LABELS = Object.freeze({ compact: '紧凑', standard: '标准', comfortable: '宽松' });

function platformBadge(conn) {
  if (conn.transport === 'console_down') return html`<${StatusBadge} kind="STALE" text="控制台已断开" />`;
  const state = conn.meta?.l2?.state;
  const label = L2_STATE_LABELS[state] ?? '连接中';
  if (state === 'live' && conn.transport === 'stream') return html`<${StatusBadge} kind="OK" text=${label} />`;
  return html`<${StatusBadge} kind="STALE" text=${label} />`;
}

function tail(id) {
  return typeof id === 'string' && id.length >= 6 ? `…${id.slice(-6)}` : '—';
}

export function TopBar({ conn, theme, density, onTheme, onDensity }) {
  const expected = conn.meta?.expected ?? null;
  const connected = conn.meta?.l2?.connected ?? null;
  const env = connected?.env ?? expected?.env ?? null;
  const group = connected?.execution_group ?? expected?.execution_group ?? null;
  const dbId = connected?.db_id ?? expected?.db_id ?? null;
  const age = conn.l2AgeMs;
  return html`<header class="qp-topbar" data-testid="topbar">
    <span class="qp-brand">QP</span>
    <span class="qp-env" data-env-kind=${envKind(env)}>${env ?? '—'}</span>
    <span class="qp-ident" title=${dbId ?? ''}>${group ?? '—'} · db ${tail(dbId)}</span>
    <span class="qp-sep" aria-hidden="true"></span>
    <span data-testid="topbar-mode" data-mode=${conn.transport === 'console_down' ? 'console_down' : (conn.meta?.l2?.state ?? 'connecting')}
      aria-live="polite">${platformBadge(conn)}</span>
    <span>UNKNOWN <${Placeholder} kind="NOT_LOADED" /></span>
    <span>HOLD <${Placeholder} kind="NOT_LOADED" /></span>
    <span class="num" title="L2 数据新鲜度（qp-web 最近一次收到 L2 应答距今）">数据 ${age === null ? '—' : fmtAgeMs(age)}</span>
    <span>长动作 <${Placeholder} kind="NOT_LOADED" /></span>
    <span class="qp-spacer"></span>
    <label class="qp-ident">皮肤
      <select aria-label="皮肤" value=${theme} onChange=${(e) => onTheme(e.currentTarget.value)}>
        ${THEMES.map((t) => html`<option value=${t.id}>${t.name}</option>`)}
      </select>
    </label>
    <label class="qp-ident">密度
      <select aria-label="密度" value=${density} onChange=${(e) => onDensity(e.currentTarget.value)}>
        ${DENSITIES.map((d) => html`<option value=${d}>${DENSITY_LABELS[d]}</option>`)}
      </select>
    </label>
  </header>`;
}

/** Second-row notices: transport failures, offline last-known, launch attempts, upgrade lock. */
export function StatusStrips({ conn }) {
  const strips = [];
  const meta = conn.meta;
  if (conn.transport === 'console_down') {
    strips.push(['stale', '控制台已断开：qp-web 不可达。交易不受影响（L2 独立运行）。在本机运行 qp up --web-only 恢复。']);
  } else if (conn.transport === 'capacity') {
    strips.push(['warn', '已有 4 个控制台窗口在线：本页未接入实时，全部视图按过期显示，写操作禁用。']);
  } else if (conn.transport === 'no_stream') {
    strips.push(['stale', '未接入实时：全部视图按过期显示。']);
  }
  if (conn.writesLocked) strips.push(['warn', '控制台已升级或重启：请刷新页面，刷新前写操作禁用。']);
  const l2 = meta?.l2;
  const lk = l2?.last_known;
  if (l2?.state === 'lost') strips.push(['warn', 'L2 进程仍在，控制通道不通。请用 CLI 检查：qp status']);
  if (l2?.state === 'stopped_clean' && lk) strips.push(['neutral', `最近已知：boot ${lk.boot_seq ?? '—'} 清洁停机。`]);
  if (l2?.state === 'not_running') {
    strips.push(['neutral', `最近已知：boot ${lk?.boot_seq ?? '—'}，状态 ${lk?.lifecycle_state ?? '—'}；未见清洁停机记录。`]);
  }
  const launch = meta?.launch;
  if (launch?.newer_than_status) {
    const code = launch.exit_code_known ? launch.exit_code : '未知';
    strips.push(['danger', `启动尝试 …${launch.launch_key_tail} 未建立控制通道，进程退出码 ${code}。`]);
  }
  return html`<div class="qp-strip-area">${strips.map(
    ([tone, text]) => html`<div class="qp-strip" data-tone=${tone} role="status">${text}</div>`,
  )}</div>`;
}
