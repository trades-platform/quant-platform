import { html, useEffect, useState } from '../lib/preact.js';
import { fmtTsUs } from '../lib/time.js';
import { viewKey } from '../lib/viewkey.js';
import { getJson, postJson } from '../lib/http.js';
import { cliResume, cliShutdownVerify } from '../lib/cli.js';
import { confirmCheck, previewExpired } from '../lib/preview.js';
import { Card, Panel } from '../ui/card.js';
import { Grid, KV } from '../ui/grid.js';
import { StatusBadge } from '../ui/status.js';
import { CliBlock, ConfirmDialog } from '../ui/dialog.js';
import { OpRow } from '../ui/dock.js';
import { useConn, useSnapshot, useView } from '../ui/context.js';
import { pageCtx, submitWrite } from '../ui/writes.js';
import { ActionButton, Page, writeBlock } from './common.js';

/** Why the resume confirmation is unavailable, or null. Mirrors ARCH §3.4 conditions. */
export function resumeBlock({ snap, pv, shown }) {
  if (!snap.capabilities.has('resume_preview')) return '此 L2 未声明 resume_preview：请用主机 CLI';
  if (!snap.capabilities.has('scoped_writes')) return '此 L2 未声明 scoped_writes：请用主机 CLI';
  if (pv.state !== 'LIVE' || shown === null) return '预览未加载或已过期：等待新鲜预览';
  if (!pv.data.complete) return `预览不完整（${pv.data.incomplete_reason ?? '—'}）：只能经 CLI 解除`;
  if (pv.data.pause.kind !== 'MANUAL') return '只能解除 MANUAL 暂停';
  if (pv.data.evidence_digest !== shown.data.evidence_digest) return '预览已变化：请点“重新审阅”后再确认';
  for (const k of ['web_instance', 'cache_epoch', 'boot_seq']) {
    if (pv.meta[k] !== shown.meta[k] || snap.instance?.[k] !== shown.meta[k]) return '平台或控制台实例已变化：等待重取';
  }
  return previewExpired(shown.data, snap.webNowUs);
}

const sameInstance = (a, b) => ['web_instance', 'cache_epoch', 'boot_seq'].every((k) => a?.[k] === b?.[k]);

function ResumeDialog({ pause, ri, onClose }) {
  const snap = useSnapshot();
  const conn = useConn();
  const key = viewKey('resume_preview', { pause_id: pause.pause_id, pause_ver: pause.pause_ver });
  const pv = useView(key);
  const [shown, setShown] = useState(null);
  const [note, setNote] = useState(null);
  useEffect(() => {
    if (pv.state !== 'LIVE') return;
    if (shown === null) setShown({ meta: pv.meta, data: pv.data });
    // Re-read after a new epoch/instance with the same digest: the dialog becomes confirmable again (§3.4).
    else if (pv.data.evidence_digest === shown.data.evidence_digest && !sameInstance(pv.meta, shown.meta)) {
      setShown({ meta: pv.meta, data: shown.data });
    }
  }, [pv.state, pv.data?.evidence_digest, pv.meta?.web_instance, pv.meta?.cache_epoch, pv.meta?.boot_seq]);
  const block = resumeBlock({ snap, pv, shown }) ?? writeBlock(snap, ri, { caps: ['scoped_writes', 'resume_preview'] });
  const confirm = async (reason) => {
    conn.store.bumpFence([key]);
    const ctx = pageCtx(snap, ri);
    const chk = await postJson('/api/actions/resume-preview', {
      pause_id: pause.pause_id, pause_ver: pause.pause_ver, expect_digest: shown.data.evidence_digest,
    });
    const now = conn.snapshot();
    const why = confirmCheck({ status: chk.status, body: chk.body, shown, pause, webNowUs: now.webNowUs, instance: now.instance, ctx });
    if (why !== null) {
      setNote(`预览已变化 / 取证失败：${why}。未发送解除请求。`);
      conn.refetch(key);
      return;
    }
    await submitWrite(snap, ctx, 'resume-manual', pause.scope_key,
      { pause_id: pause.pause_id, pause_ver: pause.pause_ver, reason }, `解除 MANUAL 暂停 ${pause.pause_id}`);
    onClose();
  };
  const reReview = () => { setNote(null); setShown(pv.state === 'LIVE' ? { meta: pv.meta, data: pv.data } : null); };
  const d = shown?.data ?? pv.data;
  const lastGate = d?.last_gate === true;
  const changed = shown !== null && pv.state === 'LIVE' && pv.data.evidence_digest !== shown.data.evidence_digest;
  return html`<${ConfirmDialog} key=${shown?.data.evidence_digest ?? 'loading'}
      title=${`解除 MANUAL 暂停 ${pause.pause_id}（${pause.scope_key} · ver ${pause.pause_ver}）`} openDoor=${true}
      blockedWhy=${block} onClose=${onClose} onConfirm=${confirm} confirmText="确认解除"
      ack=${lastGate ? '我已了解：这是该范围最后一道门，解除后下列路径可立即下单 / 接受新目标' : '我已了解解除后可能恢复下单'}>
    ${pv.state === 'NOT_LOADED' ? html`<p>正在读取影响预览…</p>` : null}
    ${d ? html`
      <p>只影响这一条暂停；不改变其他暂停、屏障、冻结与核验水位。不预测跨账户互锁与价格护栏（逐笔判定）。</p>
      ${lastGate ? html`<p><${StatusBadge} kind="UNKNOWN" text="这是该范围最后一道门" /></p>` : null}
      <${Grid} rows=${d.paths} cols=${[
        { key: 'path', label: '路径', render: (p) => `${p.strategy_id}/${p.book}/${p.account_id}` },
        { key: 'may_trade', label: '当前目标', render: (p) => (p.may_trade ? html`<${StatusBadge} kind="UNKNOWN" text="可立即下单" />` : p.blockers.join(', ')) },
        { key: 'open_for_new', label: '新目标', render: (p) => (p.open_for_new ? '可接受' : p.new_target_blockers.join(', ')) },
        { key: 'partial', label: '部分门', render: (p) => p.partial.join(', ') || '—' },
        { key: 'legs', label: '腿（命中屏障）', render: (p) => p.legs.map((l) => `${l.symbol}${l.barrier_id ? `#${l.barrier_id}@${l.barrier_state_ver}` : ''}`).join(' ') },
      ]} />
      <p><small>在上述已观测范围内仍有以下门：其他生效暂停 ${d.other_pauses.length} 条。evidence_digest <code>${d.evidence_digest.slice(0, 16)}…</code></small></p>` : null}
    ${note ? html`<p class="qp-why" role="alert">${note}</p>` : null}
    ${changed ? html`<p><button type="button" class="secondary" onClick=${reReview}>重新审阅（显示最新预览）</button></p>` : null}
  </${ConfirmDialog}>`;
}

function NewPauseDialog({ ri, onClose }) {
  const snap = useSnapshot();
  const [scope, setScope] = useState('GLOBAL');
  const [cancel, setCancel] = useState(false);
  const scopeOk = /^(GLOBAL|ACCOUNT:[a-z0-9_]{1,32}|STRATEGY:[A-Za-z][A-Za-z0-9_.-]{0,63}|BOOK:[A-Za-z][A-Za-z0-9_.-]{0,63}:[a-z0-9_]{1,16})$/.test(scope);
  const caps = cancel ? ['scoped_writes', 'pause_cancel_open'] : ['scoped_writes'];
  return html`<${ConfirmDialog} title="新建暂停" onClose=${onClose}
      blockedWhy=${scopeOk ? writeBlock(snap, ri, { caps, allowStale: true }) : '范围无效（GLOBAL / ACCOUNT:a / STRATEGY:s / BOOK:s:b）'}
      onConfirm=${async (reason) => { await submitWrite(snap, pageCtx(snap, ri), 'pause', scope, { reason, cancel_open: cancel }, `暂停 ${scope}`); onClose(); }}>
    <label>范围 <input value=${scope} onInput=${(e) => setScope(e.currentTarget.value.trim())} /></label>
    <label><input type="checkbox" checked=${cancel} onChange=${(e) => setCancel(e.currentTarget.checked)}
      disabled=${!snap.capabilities.has('pause_cancel_open')} /> 同时撤销范围内全部挂单（P1）
      ${snap.capabilities.has('pause_cancel_open') ? null : html`<small class="qp-why">此 L2 未声明 pause_cancel_open</small>`}</label>
  </${ConfirmDialog}>`;
}

function Jobs() {
  const snap = useSnapshot();
  const [jobs, setJobs] = useState(null);
  useEffect(() => { getJson('/api/deploy/jobs').then((r) => setJobs(r.body?.jobs ?? [])); }, [snap.jobs.length]);
  return html`<${Grid} rows=${jobs ?? []} cols=${[
    { key: 'job_id', label: '任务' }, { key: 'kind', label: '类型' },
    { key: 'state', label: '结局', render: (j) => html`<${StatusBadge} kind=${j.state === 'SUCCEEDED' ? 'OK' : j.state === 'FAILED' || j.state === 'ABANDONED' ? 'MANUAL_HOLD' : 'STALE'} text=${j.state} />` },
    { key: 'created_us', label: '创建', render: (j) => fmtTsUs(j.created_us ?? null) },
  ]} />`;
}

export function ControlPage() {
  const snap = useSnapshot();
  const ri = useView('runtime_info');
  const rq = useView('risk_and_queues');
  const ops = useView('operations');
  const audit = useView('audit_tail');
  const refs = useView('env_refs');
  const [dlg, setDlg] = useState(null);
  const life = ri.data?.lifecycle;
  return html`<${Page} title="运维">
    <${Card} title="暂停" v=${rq} testid="card-pauses" actions=${html`<${ActionButton} label="新建暂停…" block=${writeBlock(snap, ri, { allowStale: true })} onClick=${() => setDlg({ newPause: true })} />`}>
      <${Grid} rows=${rq.data?.pauses} stale=${rq.state === 'STALE'} cols=${[
        { key: 'pause_id', label: 'pause_id' }, { key: 'scope_key', label: '范围' },
        { key: 'kind', label: '种类', render: (p) => html`<${StatusBadge} kind=${p.kind === 'MANUAL' ? 'STALE' : 'MANUAL_HOLD'} text=${p.kind} />` },
        { key: 'pause_ver', label: 'ver', num: true }, { key: 'state', label: '状态' }, { key: 'reason', label: '原因' },
        { key: 'created_us', label: '创建', render: (p) => fmtTsUs(p.created_us) },
        { key: 'act', label: '解除', render: (p) => {
          if (p.state !== 'ACTIVE') return '—';
          if (p.kind === 'MANUAL') return html`<${ActionButton} label="解除…" danger=${true} block=${writeBlock(snap, ri, { caps: ['scoped_writes', 'resume_preview'] })} onClick=${() => setDlg({ resume: p })} />`;
          return html`<${CliBlock} command=${p.kind === 'SHUTDOWN' && p.verify_audit_id === null ? cliShutdownVerify(p) : cliResume(p)} />`;
        } },
      ]} />
    </${Card}>
    <${Card} title="停机" v=${ri}>
      ${life ? html`<${KV} rows=${[['生命周期', life.state], ['轮次', life.shutdown_attempt], ['阶段', life.phase], ['剩余挂单', life.open_orders_left]]} />
        ${life.state === 'RUNNING' ? html`<${ActionButton} label="停机…" block=${writeBlock(snap, ri)} onClick=${() => setDlg({ shutdown: true })} />` : null}
        ${life.state === 'DRAINING' ? html`<${ActionButton} label="中止停机…" block=${writeBlock(snap, ri, { allowDraining: true })} onClick=${() => setDlg({ abort: life.shutdown_attempt })} />` : null}
        ${['STOPPING', 'STOPPED_CLEAN'].includes(life.state) ? html`<p><small>停机中：拒绝全部写入。</small></p>` : null}` : null}
    </${Card}>
    <${Card} title="长动作" v=${ops}>
      ${(ops.data?.items ?? []).map((op) => html`<${OpRow} op=${op} />`)}
      ${ops.data && ops.data.items.length === 0 ? html`<p>无</p>` : null}
    </${Card}>
    <${Card} title="审计尾部" v=${audit}>
      <${Grid} rows=${audit.data?.items} cols=${[
        { key: 'ts_us', label: '时间', render: (a) => fmtTsUs(a.ts_us) }, { key: 'action', label: '动作' }, { key: 'scope_key', label: '范围' },
        { key: 'result_code', label: '结果' }, { key: 'os_user', label: '用户' }, { key: 'peer_pid', label: 'pid', num: true },
        { key: 'request_key', label: '请求键', render: (a) => html`<code>${a.request_key.slice(0, 18)}</code>` },
      ]} />
    </${Card}>
    <${Card} title="环境引用（只读；M1 不提供删除）" v=${refs}>
      <${Grid} rows=${refs.data?.items} cols=${[{ key: 'env_id', label: 'env_id', render: (r) => `${r.env_id.slice(0, 16)}…` }, { key: 'refs', label: '引用', render: (r) => r.refs.join(', ') }]} />
      <p><small>未引用候选只用主机 CLI 列出：<code>qp deploy gc --list</code></small></p>
    </${Card}>
    <${Panel} title="部署任务（磁盘状态）"><${Jobs} /></${Panel}>
    ${dlg?.resume ? html`<${ResumeDialog} pause=${dlg.resume} ri=${ri} onClose=${() => setDlg(null)} />` : null}
    ${dlg?.newPause ? html`<${NewPauseDialog} ri=${ri} onClose=${() => setDlg(null)} />` : null}
    ${dlg?.shutdown ? html`<${ConfirmDialog} title="停机" blockedWhy=${writeBlock(snap, ri)} ack="排空后 L2 自停；策略不会自动恢复" onClose=${() => setDlg(null)}
        onConfirm=${async (reason) => { await submitWrite(snap, pageCtx(snap, ri), 'shutdown', 'GLOBAL', { reason }, '停机'); setDlg(null); }}><p>范围 GLOBAL</p></${ConfirmDialog}>` : null}
    ${dlg?.abort ? html`<${ConfirmDialog} title=${`中止停机（第 ${dlg.abort} 轮）`} blockedWhy=${writeBlock(snap, ri, { allowDraining: true })} onClose=${() => setDlg(null)}
        onConfirm=${async (reason) => { await submitWrite(snap, pageCtx(snap, ri), 'shutdown-abort', 'GLOBAL', { shutdown_attempt: dlg.abort, reason }, '中止停机'); setDlg(null); }}>
      <p>回到 RUNNING；SHUTDOWN 暂停保留，策略不会自动重启。</p></${ConfirmDialog}>` : null}
  </${Page}>`;
}

export function NotFoundPage({ path, onNavigate }) {
  return html`<${Page} title="未找到页面"><p class="qp-ident">${path}</p><p><a href="/" onClick=${onNavigate}>返回总览</a></p></${Page}>`;
}
