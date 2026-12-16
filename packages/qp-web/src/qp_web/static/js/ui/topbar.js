import { html, useEffect, useRef } from '../lib/preact.js';
import { fmtAgeMs, fmtStopwatchMs, ageMsBetween, nowUsDec } from '../lib/time.js';
import { LIVENESS_TEXT } from '../lib/liveness.js';
import { CLI_STATUS } from '../lib/cli.js';
import { envKind } from '../lib/status-kinds.js';
import { DENSITIES, THEMES } from '../lib/theme.js';
import { cmpDec, sumDec } from '../lib/decimal.js';
import { Placeholder, StatusBadge } from './status.js';
import { useSnapshot, useView } from './context.js';

const DENSITY_LABELS = Object.freeze({ compact: '紧凑', standard: '标准', comfortable: '宽松' });
const tail = (id) => (typeof id === 'string' && id.length >= 6 ? `…${id.slice(-6)}` : '—');

function unknownSummary(ri) {
  if (ri.state === 'NOT_LOADED' || ri.state === 'ERROR') return null;
  const actors = ri.data.actors ?? [];
  const count = sumDec(actors.map((a) => a.unknown_cnt));
  const oldest = actors.map((a) => a.unknown_oldest_us).filter((x) => x !== null).sort(cmpDec)[0] ?? null;
  return { count, oldest, partial: ri.data.truncated === true };
}

/** Top bar: identity, liveness projection (never green without proof), UNKNOWN/HOLD/pauses, freshness, skin. */
export function TopBar({ theme, density, onTheme, onDensity }) {
  const snap = useSnapshot();
  const ri = useView('runtime_info');
  const bar = useView('barriers');
  const rq = useView('risk_and_queues');
  const meta = snap.meta;
  const c = meta?.exec?.connected ?? null;
  const env = c?.env ?? meta?.expected?.env ?? null;
  const unk = unknownSummary(ri);
  const holds = bar.data ? bar.data.barriers.filter((b) => b.state !== 'VERIFIED').length : null;
  const pauses = rq.data ? rq.data.pauses.filter((p) => p.state === 'ACTIVE').length : null;
  const liveText = snap.live ? `实时 · ${c?.lifecycle_state ?? ''}` : LIVENESS_TEXT[snap.reason] ?? '连接中';
  const prevAlarm = useRef(false);
  const alarm = unk !== null && cmpDec(unk.count, '0') > 0;
  const announce = alarm && !prevAlarm.current;
  useEffect(() => { prevAlarm.current = alarm; });
  const oldestMs = unk?.oldest ? ageMsBetween(nowUsDec(), unk.oldest) : null;
  return html`<header class="qp-topbar" data-testid="topbar">
    <span class="qp-brand">QP</span>
    <span class="qp-env" data-env-kind=${envKind(env)}>${env ?? '—'}</span>
    <span class="qp-ident" title=${c?.db_id ?? meta?.expected?.db_id ?? ''}>${c?.execution_group ?? meta?.expected?.execution_group ?? '—'} · db ${tail(c?.db_id ?? meta?.expected?.db_id)} · boot ${c?.boot_seq ?? '—'}</span>
    <span class="qp-sep" aria-hidden="true"></span>
    <span data-testid="topbar-mode" data-live=${snap.live ? 'true' : 'false'} data-reason=${snap.reason ?? ''} aria-live="polite">
      <${StatusBadge} kind=${snap.live ? 'OK' : 'STALE'} text=${liveText} />
    </span>
    <span class="qp-key-badge" role=${announce ? 'alert' : undefined}>
      ${unk === null ? html`UNKNOWN <${Placeholder} kind="NOT_LOADED" />`
        : html`<${StatusBadge} kind=${alarm ? 'UNKNOWN' : 'DISABLED'} level=${oldestMs !== null && oldestMs >= 60_000 ? 'P0' : undefined}
            text=${`UNKNOWN ${unk.partial ? '≥' : ''}${unk.count}${oldestMs !== null ? ` · ${fmtStopwatchMs(oldestMs)}` : ''}`} />`}
    </span>
    <span class="qp-key-badge">${holds === null ? html`屏障 <${Placeholder} kind="NOT_LOADED" />`
      : html`<${StatusBadge} kind=${holds > 0 ? 'MANUAL_HOLD' : 'DISABLED'} text=${`屏障 ${holds} · 暂停 ${pauses ?? '—'}`} />`}</span>
    <span class="qp-key-badge num" title="qp-web 最近一次收到 qp-exec 应答距今">数据 ${snap.execAgeMs === null ? '—' : fmtAgeMs(snap.execAgeMs)}</span>
    <span class="qp-spacer"></span>
    ${meta?.web?.gateway_url ? html`<a href=${meta.web.gateway_url} target="_blank" rel="noopener noreferrer">Gateway 工作台 ↗</a>` : null}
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

/** Second-row notices: transport failures, offline last-known, launch attempts, capability floor, upgrade lock. */
export function StatusStrips() {
  const snap = useSnapshot();
  const strips = [];
  const meta = snap.meta;
  if (snap.transport === 'console_down') {
    strips.push(['stale', '控制台已断开：浏览器到 qp-web 不通。qp-web 不托管 qp-exec，浏览器失联不表示 qp-exec 停止，但当前无法观测交易状态。可在本机运行 qp up --web-only。']);
  } else if (snap.transport === 'capacity') {
    strips.push(['warn', '已有 4 个控制台窗口在线：本页未接入实时，全部视图按过期显示，写操作禁用；30 秒后重试。']);
  } else if (snap.transport === 'no_stream') {
    strips.push(['stale', '未接入实时：全部视图按过期显示。']);
  }
  if (snap.writesLocked) strips.push(['warn', '控制台已升级或重启：请刷新页面，刷新前写操作禁用。']);
  const execMeta = meta?.exec;
  const lk = execMeta?.last_known;
  if (execMeta?.state === 'lost') strips.push(['warn', `qp-exec 进程仍在（boot ${lk?.boot_seq ?? '—'}），控制通道不通。请用 CLI 检查：${CLI_STATUS}`]);
  if (execMeta?.state === 'stopped_clean') strips.push(['neutral', `最近已知：boot ${lk?.boot_seq ?? '—'} 清洁停机。`]);
  if (execMeta?.state === 'not_running') {
    strips.push(['neutral', `最近已知：boot ${lk?.boot_seq ?? '—'}，状态 ${lk?.lifecycle_state ?? '—'}；未见清洁停机记录。`]);
  }
  if (execMeta?.start?.reason === 'IDENTITY_UNCERTAIN') strips.push(['warn', '状态文件与期望身份不符或无法读取：请用 CLI 检查后再启动。']);
  if (execMeta?.connected && !execMeta.connected.capabilities.includes('scoped_writes')) {
    strips.push(['warn', 'qp-exec 版本过旧：未声明 scoped_writes，写操作请用 CLI。']);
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
