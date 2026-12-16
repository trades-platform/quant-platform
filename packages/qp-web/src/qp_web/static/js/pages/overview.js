import { html, useState } from '../lib/preact.js';
import { cmpDec } from '../lib/decimal.js';
import { fmtTsUs } from '../lib/time.js';
import { newRequestKey, errorText } from '../lib/actions.js';
import { postJson } from '../lib/http.js';
import { Card, Panel } from '../ui/card.js';
import { Grid } from '../ui/grid.js';
import { StatusBadge } from '../ui/status.js';
import { ConfirmDialog } from '../ui/dialog.js';
import { useSnapshot, useView } from '../ui/context.js';
import { pageCtx, submitWrite } from '../ui/writes.js';
import { accountHref, strategyHref } from '../lib/router.js';
import { gatingLifecycle } from '../lib/liveness.js';
import { ActionButton, GateBadge, ObsBadge, Page, ProcBadge, isOpenBarrier, writeBlock } from './common.js';

/** Views the overview subscribes to; the first three are the safety views a GLOBAL write needs LIVE. */
export const OVERVIEW_VIEWS = Object.freeze([
  'runtime_info', 'risk_and_queues', 'operations', 'strategy_sessions', 'account_gates', 'barriers', 'baselines',
]);

/**
 * GLOBAL shutdown from `/` is gated exactly like /control: lifecycle from runtime_info only (never the welcome
 * frame) and runtime_info, risk_and_queues and operations all LIVE.
 */
export function platformGate(snap, views) {
  return { life: gatingLifecycle(views.runtime_info), block: writeBlock(snap, views.runtime_info, { views }) };
}

/** Hook-free platform card body (state and callbacks come from `Platform`). */
export function PlatformView({ snap, views, dlg, setDlg, note, start, shutdown }) {
  const ri = views.runtime_info;
  const execMeta = snap.meta?.exec;
  const { life, block } = platformGate(snap, views);
  return html`<${Panel} title="平台" testid="card-platform">
    <p>状态 <code>${execMeta?.state ?? '—'}</code> · 生命周期 <code>${life ?? '—'}</code> · 执行态 <code>${ri.data?.exec_state ?? '—'}</code>
      · 最近已知 boot <code>${execMeta?.observed_boot_seq ?? '—'}</code></p>
    ${execMeta?.start?.allowed
      ? html`<button type="button" onClick=${() => setDlg('start')} data-testid="btn-start-platform">启动平台…</button>`
      : html`<small class="qp-why">启动不可用：${execMeta?.start?.reason ?? '未知'}</small>`}
    ${life === 'RUNNING' ? html` <${ActionButton} label="停机…" block=${block} onClick=${() => setDlg('shutdown')} />` : null}
    ${note ? html`<p role="status">${note}</p>` : null}
    ${dlg === 'start' ? html`<${ConfirmDialog} title="启动平台" reason=${false} onClose=${() => setDlg(null)} onConfirm=${start}
        ack="启动后全部策略保持停止，需按上次运行清单手动恢复">
      <p>只请求 qp-exec 启动；qp-exec 用 exec.db.lock 自行裁定，不会杀进程或删锁。observed_boot_seq = <code>${execMeta.observed_boot_seq ?? 'null'}</code></p>
    </${ConfirmDialog}>` : null}
    ${dlg === 'shutdown' ? html`<${ConfirmDialog} title="停机（排空后 qp-exec 自停）" blockedWhy=${block} onClose=${() => setDlg(null)} onConfirm=${shutdown}
        ack="排空后 qp-exec 停止；qp-web 保持运行；策略不会自动恢复">
      <p>范围 <code>GLOBAL</code>。</p></${ConfirmDialog}>` : null}
  </${Panel}>`;
}

function Platform({ views }) {
  const snap = useSnapshot();
  const [dlg, setDlg] = useState(null);
  const [note, setNote] = useState(null);
  const execMeta = snap.meta?.exec;
  const start = async () => {
    const r = await postJson('/api/platform/start', { launch_key: newRequestKey(), observed_boot_seq: execMeta.observed_boot_seq });
    setNote(r.status === 202 ? '已请求启动；qp-exec 自行裁定能否启动（exec.db.lock）。' : errorText(r.body?.code) + (r.body?.reason ? ` · ${r.body.reason}` : ''));
    setDlg(null);
  };
  const shutdown = async (reason) => {
    await submitWrite(snap, pageCtx(snap, views.runtime_info), 'shutdown', 'GLOBAL', { reason }, '停机');
    setDlg(null);
  };
  return html`<${PlatformView} snap=${snap} views=${views} dlg=${dlg} setDlg=${setDlg} note=${note} start=${start} shutdown=${shutdown} />`;
}

function exceptions({ ri, sessions, gates, barriers, baselines, ops }) {
  const rows = [];
  for (const a of ri.data?.actors ?? []) {
    if (cmpDec(a.unknown_cnt, '0') > 0) rows.push({ lvl: 'P0', kind: 'UNKNOWN', obj: a.account_id, href: accountHref(a.account_id), text: `UNKNOWN ${a.unknown_cnt} · 新单门已关`, since: a.unknown_oldest_us });
  }
  for (const b of barriers.data?.barriers ?? []) {
    if (b.state === 'MANUAL_HOLD') rows.push({ lvl: 'P0', kind: '屏障', obj: `${b.account_id} #${b.barrier_id}`, href: accountHref(b.account_id), text: 'MANUAL_HOLD · 需主机 CLI 关闭', since: b.created_us });
  }
  for (const c of ri.data?.children ?? []) {
    if (c.proc_state === 'CRASHED') rows.push({ lvl: 'P1', kind: '子进程崩溃', obj: c.name, text: c.last_exit_reason ?? 'CRASHED', since: c.started_us });
  }
  for (const s of ri.data?.data?.sources ?? []) {
    if (s.status !== 'OK') rows.push({ lvl: s.role === 'REFERENCE' ? 'P1' : 'P3', kind: `${s.role} 源`, obj: s.source_id, text: s.role === 'REFERENCE' ? `${s.status} · 阻塞 qp-exec 定价` : `${s.status} · 仅影响信号，不冻账户`, since: s.last_recv_us });
  }
  for (const op of ops.data?.items ?? []) {
    if (['FAILED', 'TIMED_OUT', 'INTERRUPTED'].includes(op.state)) rows.push({ lvl: 'P2', kind: '长动作', obj: `${op.action} ${op.scope_key}`, text: `${op.state}${op.reason ? ` · ${op.reason}` : ''}`, since: op.updated_us });
  }
  for (const s of sessions.data?.items ?? []) {
    for (const t of s.current_targets ?? []) {
      if (t.blocked.length > 0) rows.push({ lvl: 'P2', kind: '目标阻塞', obj: `${s.strategy_id}/${t.book}/#${t.target_id}`, href: strategyHref(s.strategy_id), text: t.blocked.join(', '), since: null });
    }
  }
  for (const an of baselines.data?.open_anomalies ?? []) {
    if (!an.resolved) rows.push({ lvl: 'P3', kind: '对账异常', obj: `${an.account_id} #${an.anomaly_id}`, href: accountHref(an.account_id), text: an.kind, since: an.detected_us });
  }
  for (const g of gates.data?.items ?? []) {
    if (!g.gate_open && cmpDec(g.unknown_cnt, '0') === 0) rows.push({ lvl: 'P2', kind: '交易门关闭', obj: g.account_id, href: accountHref(g.account_id), text: g.reasons.join(', ') || '—', since: null });
  }
  return rows.sort((a, b) => a.lvl.localeCompare(b.lvl));
}

export function OverviewPage({ onNavigate }) {
  // fixed list, fixed order: one useView per entry on every render
  const v = Object.fromEntries(OVERVIEW_VIEWS.map((k) => [k, useView(k)]));
  const { runtime_info: ri, strategy_sessions: sessions, account_gates: gates, barriers, baselines, operations: ops } = v;
  const safety = { runtime_info: ri, risk_and_queues: v.risk_and_queues, operations: ops };
  const sources = [ri, sessions, gates, barriers, baselines, ops];
  const allLive = sources.every((v) => v.state === 'LIVE');
  const anyMissing = sources.some((v) => v.state === 'NOT_LOADED' || v.state === 'ERROR');
  const rows = exceptions({ ri, sessions, gates, barriers, baselines, ops });
  const link = (r) => (r.href ? html`<a href=${r.href} onClick=${onNavigate}>${r.obj}</a>` : r.obj);
  return html`<${Page} title="总览">
    <${Platform} views=${safety} />
    <div class="qp-lanes">
      <${Card} title="策略" v=${sessions}>
        <${Grid} rows=${sessions.data?.items} stale=${sessions.state === 'STALE'} cols=${[
          { key: 'strategy_id', label: '策略', render: (s) => html`<a href=${strategyHref(s.strategy_id)} onClick=${onNavigate}>${s.strategy_id}</a>` },
          { key: 'proc', label: '进程', render: (s) => html`<${ProcBadge} state=${s.process.proc_state} host=${s.host_state} />` },
        ]} />
      </${Card}>
      <${Card} title="qp-exec" v=${ri}>
        ${ri.data ? html`<p>生命周期 <code>${ri.data.lifecycle.state}</code> · <code>${ri.data.exec_state}</code></p>
          <p>事件循环 <${ObsBadge} obs=${ri.data.loop.obs} /> lag <span class="num">${ri.data.loop.lag_ms ?? '—'}</span> ms</p>
          <p>Journal <${ObsBadge} obs=${ri.data.journal.obs} /> 写错误 <span class="num">${ri.data.journal.write_errors}</span></p>` : null}
      </${Card}>
      <${Card} title="会话" v=${ri}>
        <${Grid} rows=${ri.data?.sessions} stale=${ri.state === 'STALE'} cols=${[
          { key: 'gw', label: 'Gateway', render: (s) => s.domain.gateway_id },
          { key: 'state', label: '状态', render: (s) => html`<${StatusBadge} kind=${s.state === 'LIVE' ? 'OK' : 'STALE'} text=${s.state} />` },
        ]} />
      </${Card}>
      <${Card} title="账户" v=${gates}>
        <${Grid} rows=${gates.data?.items} stale=${gates.state === 'STALE'} cols=${[
          { key: 'account_id', label: '账户', render: (g) => html`<a href=${accountHref(g.account_id)} onClick=${onNavigate}>${g.account_id}</a>` },
          { key: 'gate', label: '门', render: (g) => html`<${GateBadge} open=${g.gate_open} />` },
          { key: 'unknown_cnt', label: 'UNKNOWN', num: true, render: (g) => cmpDec(g.unknown_cnt, '0') > 0 ? html`<${StatusBadge} kind="UNKNOWN" text=${g.unknown_cnt} />` : g.unknown_cnt },
        ]} />
      </${Card}>
    </div>
    <article class=${allLive ? 'qp-card' : 'qp-card is-stale'} data-testid="card-exceptions" data-stale=${allLive ? 'false' : 'true'}>
      <header><h2>异常优先（${rows.length}）</h2></header>
      <div class="qp-card-body">
        ${rows.length === 0
          ? (allLive ? html`<p><${StatusBadge} kind="OK" text="在已观测范围内没有当前异常" /></p>`
            : html`<p><${StatusBadge} kind="STALE" text=${anyMissing ? '尚未加载全部来源，无法确认无异常' : '数据过期，无法确认无异常'} /></p>`)
          : html`<${Grid} rows=${rows} cols=${[
              { key: 'lvl', label: '级' }, { key: 'kind', label: '类别' }, { key: 'obj', label: '对象', render: link },
              { key: 'text', label: '状态/说明' }, { key: 'since', label: '起始', render: (r) => fmtTsUs(r.since) },
            ]} />`}
        ${ri.data?.truncated ? html`<p><small>runtime_info 已截断：UNKNOWN 等计数为“≥”。</small></p>` : null}
      </div>
    </article>
  </${Page}>`;
}
