import { html, useState } from '../lib/preact.js';
import { fmtTsUs } from '../lib/time.js';
import { Card, Panel } from '../ui/card.js';
import { Grid, KV } from '../ui/grid.js';
import { StatusBadge } from '../ui/status.js';
import { ConfirmDialog } from '../ui/dialog.js';
import { useSnapshot, useView } from '../ui/context.js';
import { pageCtx, submitWrite } from '../ui/writes.js';
import { ActionButton, NotWired, ObsBadge, Page, ProcBadge, writeBlock } from './common.js';

function Module({ title, obs, rows, children }) {
  const quiet = obs && (obs.state === 'DISABLED' || obs.state === 'UNOBSERVED');
  return html`<div class="qp-module" data-obs=${obs?.state ?? ''}>
    <h3>${title} <${ObsBadge} obs=${obs} /> <small>${obs ? fmtTsUs(obs.sampled_us) : ''}</small></h3>
    ${quiet ? html`<p><small>${obs.state === 'DISABLED' ? '未启用' : '没有可用的观测手段'}</small></p>` : html`<${KV} rows=${rows ?? []} />${children}`}
  </div>`;
}

export function ModulesPage() {
  const snap = useSnapshot();
  const ri = useView('runtime_info');
  const subs = useView('data_subscribers');
  const sessions = useView('strategy_sessions');
  const [dlg, setDlg] = useState(false);
  const d = ri.data;
  return html`<${Page} title="内部模块">
    ${d?.truncated ? html`<p><${StatusBadge} kind="STALE" text="runtime_info 已截断：卡片不是全集" /></p>` : null}
    <${Card} title="qp-exec 核心写者" v=${ri} testid="card-modules">
      ${d ? html`<div class="qp-module-grid">
        <${Module} title="事件循环" obs=${d.loop.obs} rows=${[['lag ms', d.loop.lag_ms], ['P99', d.loop.lag_p99_ms], ['max', d.loop.lag_max_ms]]} />
        <${Module} title="Journal" obs=${d.journal.obs} rows=${[['synchronous', d.journal.synchronous], ['WAL bytes', d.journal.wal_bytes], ['60s 提交', d.journal.commits_60s], ['P99 us', d.journal.commit_p99_us], ['写错误', d.journal.write_errors], ['收件箱', d.journal.inbox_backlog]]} />
        <${Module} title="参考报价缓存" obs=${d.ref.obs} rows=${[['订阅/上限', `${d.ref.subscribed_cnt}/${d.ref.subscribe_cap}`], ['ref_gen', d.ref.ref_gen], ['过期条数', d.ref.stale_cnt]]} />
        <${Module} title="对账器（全局）" obs=${d.recon.obs} rows=${[['最近核验（全局）', fmtTsUs(d.recon.last_verify_us)], ['未核销', d.recon.open_anomalies]]}><${NotWired} what="逐账户核验时间" /></${Module}>
        <${Module} title="告警与机外心跳" obs=${d.alert.obs} rows=${[['队列', d.alert.queue_depth], ['Webhook', fmtTsUs(d.alert.last_webhook_us)], ['心跳', fmtTsUs(d.alert.last_heartbeat_us)], ['降级', d.alert.degraded_reason]]} />
        <${Module} title="qp-ctl" obs=${d.ctl.obs} rows=${[['连接', d.ctl.conn_count], ['60s 读', d.ctl.reads_60s], ['P99 us', d.ctl.read_p99_us], ['慢断开', d.ctl.slow_disconnects]]} />
        <${Module} title="Gateway / Agent" obs=${d.gateway.obs} rows=${[['已知暂停', d.gateway.known_paused === null ? '未观测' : String(d.gateway.known_paused)]]} />
      </div>` : null}
    </${Card}>
    <${Card} title="会话与账户就绪度" v=${ri}>
      <${Grid} rows=${d?.sessions} cols=${[{ key: 'broker', label: 'broker', render: (s) => s.domain.broker_id }, { key: 'gw', label: 'gateway_id', render: (s) => s.domain.gateway_id }, { key: 'id', label: 'identity', render: (s) => s.domain.identity }, { key: 'session_gen', label: 'session_gen' }, { key: 'state', label: '状态' }]} />
      <p><small>未接入（M1）：conn_instance、seq_epoch、重连次数、RPC P99、游标滞后</small></p>
      <${Grid} rows=${d?.actors} cols=${[{ key: 'account_id', label: '账户' }, { key: 'gate_open', label: '门', render: (a) => (a.gate_open ? 'OPEN' : 'CLOSED') }, { key: 'mailbox_depth', label: '邮箱', num: true }, { key: 'active_intents', label: '活动意图', num: true }, { key: 'unknown_cnt', label: 'UNKNOWN', num: true }, { key: 'cancel', label: 'P0–P3', render: (a) => a.cancel_p0_p3.join('/') }]} />
    </${Card}>
    <${Card} title="qp-data" v=${ri} actions=${d?.data ? html`<${ActionButton} label="重启 qp-data…" block=${d.data.run_id === null ? '没有 run_id' : writeBlock(snap, ri)} onClick=${() => setDlg(true)} />` : null}>
      ${d ? html`<${Module} title="qp-data（自报采样）" obs=${d.data.obs} rows=${[['进程', d.data.proc_state], ['run_id', d.data.run_id], ['DataFeed', d.data.feed_addr]]} />
        <${Grid} rows=${d.data.sources} cols=${[
          { key: 'source_id', label: '源' },
          { key: 'role', label: '角色', render: (s) => html`<span class="qp-role" data-role=${s.role} data-bad=${s.status !== 'OK' ? 'true' : 'false'}>${s.role}${s.status !== 'OK' ? (s.role === 'SIGNAL' ? ' · 仅影响信号，不冻账户' : ' · 阻塞 qp-exec 定价') : ''}</span>` },
          { key: 'status', label: '状态' }, { key: 'src_gen', label: 'src_gen', num: true }, { key: 'lag_ms', label: '延迟 ms', num: true },
          { key: 'reconnects', label: '重连', num: true }, { key: 'last_error', label: '最近错误' },
        ]} />` : null}
    </${Card}>
    <${Card} title="qp-data 订阅者" v=${subs}>
      <${Grid} rows=${subs.data?.items} cols=${[{ key: 'strategy_id', label: '策略' }, { key: 'queue_depth', label: '队列', num: true }, { key: 'dropped_cnt', label: '丢弃', num: true }, { key: 'last_delivered_us', label: '最近送达', render: (r) => fmtTsUs(r.last_delivered_us) }]} />
    </${Card}>
    <${Card} title="L3 进程" v=${ri}>
      <${Grid} rows=${(d?.children ?? []).filter((c) => c.kind === 'strategy')} cols=${[
        { key: 'name', label: '策略' }, { key: 'pid', label: 'PID', num: true }, { key: 'proc', label: '进程', render: (c) => html`<${ProcBadge} state=${c.proc_state} />` },
        { key: 'run_id', label: 'run_id' }, { key: 'started_us', label: '启动', render: (c) => fmtTsUs(c.started_us) },
        { key: 'last_exit_reason', label: '上次退出' },
        { key: 'hb', label: '心跳', render: (c) => fmtTsUs((sessions.data?.items ?? []).find((s) => s.strategy_id === c.name)?.last_hb_us ?? null) },
      ]} />
    </${Card}>
    <${Panel} title="qp-web 自身">
      <${KV} rows=${[['版本', snap.meta?.web?.web_ver], ['web_instance', snap.meta?.web?.web_instance], ['SSE 客户端', `${snap.meta?.web?.sse_clients ?? '—'}/${snap.meta?.web?.sse_clients_max ?? '—'}`], ['缓存条目', snap.meta?.web?.cache_entries], ['qp-exec 重连', snap.meta?.web?.exec_reconnects]]} />
    </${Panel}>
    ${dlg ? html`<${ConfirmDialog} title="重启 qp-data" blockedWhy=${writeBlock(snap, ri)} onClose=${() => setDlg(false)}
        onConfirm=${async (reason) => { await submitWrite(snap, pageCtx(snap, ri), 'data-restart', 'GLOBAL', { run_id: d.data.run_id, reason }, '重启 qp-data'); setDlg(false); }}>
      <p>run_id <code>${d.data.run_id}</code>。各 L3 经有序控制帧收到新地址并产生 GAP；只影响信号。</p>
    </${ConfirmDialog}>` : null}
  </${Page}>`;
}
