import { html, useState } from '../lib/preact.js';
import { fmtTsUs } from '../lib/time.js';
import { lastRunCandidates, runSerialRestore } from '../lib/restore.js';
import { viewKey } from '../lib/viewkey.js';
import { getJson, postJson } from '../lib/http.js';
import { parseJson, stringifyJson } from '../lib/jsonl.js';
import { STRATEGY_ID_RE, STRATEGY_NEW_HREF, strategyDeployHref, strategyHref } from '../lib/router.js';
import { Card, Panel } from '../ui/card.js';
import { Grid, KV } from '../ui/grid.js';
import { Num } from '../ui/num.js';
import { Placeholder, StatusBadge } from '../ui/status.js';
import { CliBlock, ConfirmDialog } from '../ui/dialog.js';
import { OpRow } from '../ui/dock.js';
import { useSnapshot, useView } from '../ui/context.js';
import { pageCtx, submitWrite } from '../ui/writes.js';
import { cliResume } from '../lib/cli.js';
import { prevDec } from '../lib/decimal.js';
import { deployExpect } from '../lib/cas.js';
import { ActionButton, NotWired, Page, ProcBadge, writeBlock } from './common.js';

const TERMINAL = new Set(['SUCCEEDED', 'FAILED', 'TIMED_OUT', 'INTERRUPTED']);

async function waitOperation(opId, timeoutMs = 120_000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const r = await getJson(`/api/views/${viewKey('operation', { operation_id: opId })}`);
    const st = r.body?.data?.state;
    if (TERMINAL.has(st)) return st;
    await new Promise((res) => setTimeout(res, 1_000));
  }
  return 'TIMED_OUT_WAITING';
}

function sessionOf(sessions, id) {
  return (sessions.data?.items ?? []).find((s) => s.strategy_id === id) ?? null;
}

function mismatch(cat, ses) {
  const proc = ses?.process?.proc_state;
  if (!proc) return null;
  if (cat.desired_state === 'STOPPED' && proc === 'LIVE') return 'danger';
  if (cat.desired_state === 'RUNNING' && proc === 'ABSENT') return 'warn';
  return null;
}

/** start / stop / restart dialog with pins taken from the rows the operator is looking at. */
export function StratActionDialog({ kind, cat, ses, ri, onClose }) {
  const snap = useSnapshot();
  const gen = cat.active_generation;
  const params = kind === 'start'
    ? { strategy_id: cat.strategy_id, generation: gen, expected_desired_ver: cat.desired_ver }
    : { strategy_id: cat.strategy_id, generation: gen, expected_desired_ver: cat.desired_ver, run_id: ses?.process?.run_id };
  const missing = gen === null ? '没有激活代次' : kind !== 'start' && !ses?.process?.run_id ? '没有运行实例 run_id' : null;
  const route = { start: 'strat-start', stop: 'strat-stop', restart: 'strat-restart' }[kind];
  const title = { start: `启动 ${cat.strategy_id}`, stop: `停止 ${cat.strategy_id}`, restart: `重启 ${cat.strategy_id}` }[kind];
  const plan = ses?.plan_summary?.schedules ?? [];
  return html`<${ConfirmDialog} title=${title} openDoor=${kind !== 'stop'} reason=${false}
      blockedWhy=${missing ?? writeBlock(snap, ri)}
      ack=${kind === 'start' ? '我已了解：今日已过的定点触发不会补发' : kind === 'restart' ? 'VERIFY 未收敛则以 FAILED(NOT_CLEARED) 结束，不派生' : null}
      onClose=${onClose}
      onConfirm=${async () => { await submitWrite(snap, pageCtx(snap, ri), route, `STRATEGY:${cat.strategy_id}`, params, title); onClose(); }}>
    <${KV} rows=${[['代次', gen], ['expected_desired_ver', cat.desired_ver], ['run_id', params.run_id ?? '—'], ['boot', snap.meta?.exec?.connected?.boot_seq]]} />
    ${kind === 'stop' ? html`<p>FENCE → CANCEL → VERIFY；只撤本策略挂单，同账户其他策略不受影响。</p>` : null}
    ${kind === 'start' && plan.length > 0 ? html`<p>定点：${plan.map((s) => html`<code>${s.at}</code> `)}（今日已过的不补）</p>` : null}
  </${ConfirmDialog}>`;
}

function LastRun({ catalog, ri, rq }) {
  const snap = useSnapshot();
  const [rows, setRows] = useState(null);
  const [stopReq, setStopReq] = useState({ stop: false });
  const [confirm, setConfirm] = useState(false);
  const boot = ri.data?.boot_seq ?? snap.meta?.exec?.connected?.boot_seq ?? null;
  const { candidates, excluded } = lastRunCandidates(catalog.data?.items ?? [], boot);
  if (candidates.length === 0 && excluded.length === 0) return null;
  const hardPauses = (rq.data?.pauses ?? []).filter((p) => p.state === 'ACTIVE' && p.kind !== 'MANUAL');
  const block = hardPauses.length > 0 ? `需先在主机上解除 ${hardPauses.length} 条 SHUTDOWN/EMERGENCY 暂停` : writeBlock(snap, ri);
  const run = async () => {
    setConfirm(false);
    const flag = { stop: false };
    setStopReq(flag);
    const ctx = pageCtx(snap, ri);
    await runSerialRestore(candidates.map((c) => ({ strategy_id: c.strategy_id, generation: c.active_generation, desired_ver: c.desired_ver })), {
      start: async (row) => {
        const r = await submitWrite(snap, ctx, 'strat-start', `STRATEGY:${row.strategy_id}`,
          { strategy_id: row.strategy_id, generation: row.generation, expected_desired_ver: row.desired_ver }, `恢复 ${row.strategy_id}`);
        return r.cls === 'EXECUTED' ? { ok: true, operation_id: r.body.result.operation_id } : { ok: false, reason: r.body?.code ?? r.cls };
      },
      waitOperation,
      onUpdate: setRows,
      shouldStop: () => flag.stop,
    });
  };
  return html`<${Card} title=${`上次运行清单（boot ${boot ? prevDec(boot) : '—'} → ${boot ?? '—'}）`} v=${catalog} testid="card-last-run">
    <${Grid} rows=${candidates} cols=${[
      { key: 'strategy_id', label: '策略' },
      { key: 'gen', label: '代次', render: (c) => `#${c.last_run.generation}` },
      { key: 'exit', label: '上次退出', render: (c) => html`<${StatusBadge} kind=${c.last_run.prev_exit === 'CLEAN' ? 'DISABLED' : 'UNKNOWN'} text=${c.last_run.prev_exit} />` },
      { key: 'desired_ver', label: 'desired_ver', num: true },
    ]} />
    ${excluded.length > 0 ? html`<p><small>不自动列入：${excluded.map((e) => `${e.strategy_id}（${e.why}）`).join('；')}</small></p>` : null}
    ${hardPauses.map((p) => html`<${CliBlock} command=${cliResume(p)} />`)}
    <${ActionButton} label="按清单逐个恢复…" block=${candidates.length === 0 ? '没有可恢复的策略' : block} danger=${true} onClick=${() => setConfirm(true)} />
    ${rows ? html`<button type="button" class="secondary" onClick=${() => { stopReq.stop = true; }}>停止后续（不影响已发送的）</button>
      <${Grid} rows=${rows} cols=${[{ key: 'strategy_id', label: '策略' }, { key: 'state', label: '状态' }, { key: 'reason', label: '原因' }]} />` : null}
    ${confirm ? html`<${ConfirmDialog} title="按上次运行清单恢复" openDoor=${true} reason=${false} onClose=${() => setConfirm(false)} onConfirm=${run}
        ack="逐个发送 strat_start，前一个长动作成功才发下一个，首个失败即停；页面关闭不续跑">
      <${Grid} rows=${candidates} cols=${[{ key: 'strategy_id', label: '策略' }, { key: 'active_generation', label: '代次' }, { key: 'desired_ver', label: 'desired_ver', num: true }]} />
    </${ConfirmDialog}>` : null}
  </${Card}>`;
}

export function StrategiesPage({ onNavigate }) {
  const catalog = useView('strategy_catalog');
  const sessions = useView('strategy_sessions');
  const ops = useView('operations?active_only=true');
  const ri = useView('runtime_info');
  const rq = useView('risk_and_queues');
  const snap = useSnapshot();
  const [dlg, setDlg] = useState(null);
  const opFor = (id) => (ops.data?.items ?? []).find((o) => o.strategy_id === id) ?? null;
  const hasTargets = snap.capabilities.has('current_targets');
  return html`<${Page} title="策略">
    <p><a role="button" href=${STRATEGY_NEW_HREF} onClick=${onNavigate}>新建策略</a></p>
    <${LastRun} catalog=${catalog} ri=${ri} rq=${rq} />
    <${Card} title="策略列表（期望 / 进程 / 旧单 三态分列）" v=${catalog} testid="card-strategies">
      <${Grid} rows=${catalog.data?.items} stale=${catalog.state === 'STALE'} rowKey=${(c) => c.strategy_id} cols=${[
        { key: 'strategy_id', label: '策略', render: (c) => html`<a href=${strategyHref(c.strategy_id)} onClick=${onNavigate}>${c.strategy_id}</a>` },
        { key: 'desired', label: '期望', render: (c) => html`<span class="qp-intent" data-intent=${c.desired_state}>${c.desired_state}@${c.desired_ver}</span>` },
        { key: 'proc', label: '进程', render: (c) => {
          const s = sessionOf(sessions, c.strategy_id);
          if (!s) return hasTargets ? html`<${StatusBadge} kind="UNOBSERVED" text="无会话行" />` : html`<${Placeholder} kind="NOT_NEGOTIATED" />`;
          return html`<span data-mismatch=${mismatch(c, s) ?? ''}><${ProcBadge} state=${s.process.proc_state} host=${s.host_state} /></span>`;
        } },
        { key: 'cleared', label: '旧单', render: (c) => html`<${StatusBadge} kind=${c.cleared ? 'DISABLED' : 'STALE'} text=${c.cleared ? '已清' : '未清'} />` },
        { key: 'gen', label: '激活/最新', render: (c) => `#${c.active_generation ?? '—'} / #${c.latest_generation ?? '—'}` },
        { key: 'targets', label: '当前目标', render: (c) => {
          if (!hasTargets) return html`<${Placeholder} kind="NOT_NEGOTIATED" />`;
          const t = sessionOf(sessions, c.strategy_id)?.current_targets ?? [];
          return t.length === 0 ? '无' : t.map((x) => `${x.state}${x.blocked.length ? `(${x.blocked.join(',')})` : ''}`).join('; ');
        } },
        { key: 'op', label: '长动作', render: (c) => { const o = opFor(c.strategy_id); return o ? `${o.action}·${o.phase}` : '—'; } },
        { key: 'act', label: '操作', render: (c) => {
          const s = sessionOf(sessions, c.strategy_id);
          const block = (opFor(c.strategy_id) ? '已有进行中的长动作' : null) ?? writeBlock(snap, ri);
          return c.desired_state === 'RUNNING'
            ? html`<${ActionButton} label="停止" block=${block} onClick=${() => setDlg({ kind: 'stop', cat: c, ses: s })} />
                   <${ActionButton} label="重启" block=${block} onClick=${() => setDlg({ kind: 'restart', cat: c, ses: s })} />`
            : html`<${ActionButton} label="启动" danger=${true} block=${block ?? (c.cleared ? null : '旧单未清')} onClick=${() => setDlg({ kind: 'start', cat: c, ses: s })} />`;
        } },
      ]} />
    </${Card}>
    ${dlg ? html`<${StratActionDialog} kind=${dlg.kind} cat=${dlg.cat} ses=${dlg.ses} ri=${ri} onClose=${() => setDlg(null)} />` : null}
  </${Page}>`;
}

function GenerationDiff({ strategyId, gens }) {
  const [a, setA] = useState(null);
  const [b, setB] = useState(null);
  const [diff, setDiff] = useState(null);
  const fetchBody = async (kind, sha) => {
    const r = await getJson(`/api/views/${viewKey('config_blob', { kind, sha256: sha })}`);
    const body = r.body?.data?.body;
    if (typeof body !== 'string') return ['（读取失败）'];
    try {
      return stringifyJson(parseJson(body), 2).split('\n');
    } catch {
      return body.split('\n');
    }
  };
  const load = async () => {
    const out = [];
    for (const kind of ['PARAMS', 'BOOK_CONFIG']) {
      const sha = (g) => (kind === 'PARAMS' ? g.params_hash : g.book_cfg_hash);
      const left = await fetchBody(kind, sha(a));
      const right = await fetchBody(kind, sha(b));
      for (let i = 0; i < Math.max(left.length, right.length); i += 1) {
        if (left[i] !== right[i]) out.push({ kind, line: String(i + 1), a: left[i] ?? '', b: right[i] ?? '' });
      }
    }
    setDiff(out);
  };
  const byGen = (v) => gens.find((g) => g.generation === v) ?? null;
  const opts = gens.map((g) => html`<option value=${g.generation}>#${g.generation} ${g.state}</option>`);
  return html`<div class="qp-diff">
    <label>A <select onChange=${(e) => setA(byGen(e.currentTarget.value))}><option value="">—</option>${opts}</select></label>
    <label>B <select onChange=${(e) => setB(byGen(e.currentTarget.value))}><option value="">—</option>${opts}</select></label>
    <button type="button" class="secondary" disabled=${!a || !b} onClick=${load}>比较 ${strategyId} 两代配置</button>
    ${diff ? html`<${Grid} rows=${diff} cols=${[{ key: 'kind', label: '类型' }, { key: 'line', label: '行', num: true },
      { key: 'a', label: 'A', render: (r) => html`<code class="qp-del">− ${r.a}</code>` }, { key: 'b', label: 'B', render: (r) => html`<code class="qp-ins">+ ${r.b}</code>` }]} />` : null}
  </div>`;
}

/** A money column: `*_e4` wire strings always render through Num kind="e4", never as raw integers. */
export const e4Col = (key, label) => ({ key, label, num: true, render: (r) => html`<${Num} kind="e4" v=${r[key]} />` });

export const LEDGER_CASH_COLS = Object.freeze([
  { key: 'account_id', label: '账户' }, { key: 'book', label: 'book' },
  e4Col('settled_cash_e4', '结算现金'), e4Col('reserved_cash_e4', '预占'), e4Col('realized_pnl_e4', '已实现盈亏'),
]);

export function StrategyPage({ strategyId, onNavigate }) {
  const snap = useSnapshot();
  const catalog = useView(viewKey('strategy_catalog', { strategy_id: strategyId }));
  const sessions = useView('strategy_sessions');
  const gens = useView(viewKey('strategy_generations', { strategy_id: strategyId }));
  const audit = useView(viewKey('audit_tail', { scope: `STRATEGY:${strategyId}` }));
  const ledger = useView(viewKey('ledger_detail', { strategy_id: strategyId }));
  const ops = useView('operations?active_only=true');
  const ri = useView('runtime_info');
  const [dlg, setDlg] = useState(null);
  const cat = catalog.data?.items?.[0] ?? null;
  const ses = sessionOf(sessions, strategyId);
  const op = (ops.data?.items ?? []).find((o) => o.strategy_id === strategyId) ?? null;
  if (catalog.state === 'LIVE' && cat === null) {
    return html`<${Page} title="未找到策略"><p><code>${strategyId}</code> 不在策略目录中。</p><a href="/strategies" onClick=${onNavigate}>返回列表</a></${Page}>`;
  }
  const busy = op ? '已有进行中的长动作' : null;
  const switchBlock = (g) => busy
    ?? writeBlock(snap, ri, { caps: ['scoped_writes', 'switch_cas'] })
    ?? (cat && cat.active_generation !== null && cat.book_ver === null ? '缺 book_ver，无法钉住版本' : null)
    ?? (g.state === 'REGISTERED' ? null : '只能激活 REGISTERED 代次');
  return html`<${Page} title=${`策略 ${strategyId}`}>
    ${cat ? html`<p class="qp-actions">
      <span class="qp-intent" data-intent=${cat.desired_state}>期望 ${cat.desired_state}@${cat.desired_ver}</span>
      ${ses ? html`<${ProcBadge} state=${ses.process.proc_state} host=${ses.host_state} />` : null}
      <${StatusBadge} kind=${cat.cleared ? 'DISABLED' : 'STALE'} text=${cat.cleared ? '旧单已清' : '旧单未清'} />
      ${cat.stop_reason ? html`<code>${cat.stop_reason}</code>` : null}
      ${cat.desired_state === 'RUNNING'
        ? html`<${ActionButton} label="停止" block=${busy ?? writeBlock(snap, ri)} onClick=${() => setDlg('stop')} />
               <${ActionButton} label="重启" block=${busy ?? writeBlock(snap, ri)} onClick=${() => setDlg('restart')} />`
        : html`<${ActionButton} label="启动" danger=${true} block=${busy ?? writeBlock(snap, ri) ?? (cat.cleared ? null : '旧单未清')} onClick=${() => setDlg('start')} />`}
      <a role="button" class="secondary outline" href=${strategyDeployHref(strategyId)} onClick=${onNavigate}>登记新代次</a>
    </p>` : null}
    ${op ? html`<${Panel} title="进行中的长动作"><${OpRow} op=${op} /></${Panel}>` : null}
    <${Card} title="运行" v=${sessions}>
      ${ses ? html`<${KV} rows=${[
        ['PID', ses.process.pid], ['run_id', ses.process.run_id], ['租约', ses.lease_conn_gen], ['心跳', fmtTsUs(ses.last_hb_us)],
        ['loop lag ms', ses.loop_lag_ms], ['data lag ms', ses.data_lag_ms],
        ['link 背压', ses.link ? `hi ${ses.link.hi_queue} · lo ${ses.link.lo_coalesced}` : null],
        ['plan_hash', ses.plan_hash ? `${ses.plan_hash.slice(0, 12)}…` : null],
        ['触发计数', ses.triggers ? `dispatched ${ses.triggers.dispatched} · missed ${ses.triggers.missed_start}/${ses.triggers.missed_late}` : null],
      ]} />
      <${NotWired} what="当日逐定点触发状态" />` : html`<p>无会话行</p>`}
    </${Card}>
    <${Card} title="当前目标" v=${sessions}>
      ${!snap.capabilities.has('current_targets') ? html`<p><${Placeholder} kind="NOT_NEGOTIATED" /></p>`
        : html`<${Grid} rows=${ses?.current_targets ?? []} cols=${[
          { key: 'book', label: 'book' }, { key: 'generation', label: '代次', num: true }, { key: 'target_id', label: '目标', num: true },
          { key: 'state', label: '状态' }, { key: 'state_ver', label: 'state_ver', num: true },
          { key: 'blocked', label: 'blocked', render: (t) => t.blocked.join(', ') || '—' },
          { key: 'act', label: '操作', render: (t) => html`<${ActionButton} label="撤回" block=${writeBlock(snap, ri)} onClick=${() => setDlg({ withdraw: t })} />` },
        ]} />`}
    </${Card}>
    <${Card} title="代次" v=${gens}>
      <${Grid} rows=${gens.data?.items} cols=${[
        { key: 'generation', label: '代次', num: true }, { key: 'state', label: '状态' }, { key: 'entry_point', label: '入口点' },
        { key: 'env_id', label: 'env', render: (g) => `${g.env_id.slice(0, 10)}…` },
        { key: 'registered_us', label: '登记', render: (g) => fmtTsUs(g.registered_us) },
        { key: 'act', label: '操作', render: (g) => html`<${ActionButton} label="激活此代次" danger=${true} block=${switchBlock(g)} onClick=${() => setDlg({ switchTo: g })} />` },
      ]} />
      ${gens.data ? html`<${GenerationDiff} strategyId=${strategyId} gens=${gens.data.items} />` : null}
    </${Card}>
    <${Card} title="子账本" v=${ledger}>
      <${Grid} rows=${ledger.data?.cash_rows} cols=${LEDGER_CASH_COLS} />
    </${Card}>
    <${Card} title="审计（STRATEGY 与 BOOK 范围）" v=${audit}>
      <${Grid} rows=${audit.data?.items} cols=${[
        { key: 'ts_us', label: '时间', render: (a) => fmtTsUs(a.ts_us) }, { key: 'action', label: '动作' }, { key: 'scope_key', label: '范围' },
        { key: 'result_code', label: '结果' }, { key: 'request_key', label: '请求键', render: (a) => html`<code>${a.request_key.slice(0, 18)}</code>` },
      ]} />
    </${Card}>
    ${cat && ['start', 'stop', 'restart'].includes(dlg) ? html`<${StratActionDialog} kind=${dlg} cat=${cat} ses=${ses} ri=${ri} onClose=${() => setDlg(null)} />` : null}
    ${dlg?.withdraw ? html`<${ConfirmDialog} title=${`撤回目标 #${dlg.withdraw.target_id}`} blockedWhy=${writeBlock(snap, ri)} onClose=${() => setDlg(null)}
        onConfirm=${async (reason) => { const t = dlg.withdraw; await submitWrite(snap, pageCtx(snap, ri), 'withdraw', `BOOK:${strategyId}:${t.book}`,
          { strategy_id: strategyId, book: t.book, generation: t.generation, target_id: t.target_id, reason }, `撤回 ${strategyId}#${t.target_id}`); setDlg(null); }}>
      <${KV} rows=${[['完整目标键', `${strategyId}/${dlg.withdraw.book}/#${dlg.withdraw.generation}/${dlg.withdraw.target_id}`]]} />
    </${ConfirmDialog}>` : null}
    ${dlg?.switchTo && cat ? html`<${ConfirmDialog} title=${`激活代次 #${dlg.switchTo.generation}`} openDoor=${true} reason=${false}
        blockedWhy=${switchBlock(dlg.switchTo)} ack="运行中会封旧会话、撤旧单并核验终态后激活并派生新实例" onClose=${() => setDlg(null)}
        onConfirm=${async () => { await submitWrite(snap, pageCtx(snap, ri), 'strat-switch', `STRATEGY:${strategyId}`,
          { strategy_id: strategyId, target_generation: dlg.switchTo.generation, expected_active_generation: cat.active_generation, expected_book_ver: cat.book_ver },
          `切代 ${strategyId}→#${dlg.switchTo.generation}`); setDlg(null); }}>
      <${KV} rows=${[['当前激活', cat.active_generation], ['expected_book_ver', cat.book_ver]]} />
    </${ConfirmDialog}>` : null}
  </${Page}>`;
}

const STEPS = Object.freeze(['选代码', '备环境', '填参数', '配 book', '校验', '登记', '激活', '启动']);

function JsonEditor({ label, text, onText }) {
  let err = null;
  try {
    if (text.trim() !== '') parseJson(text);
  } catch (e) {
    err = e.message;
  }
  return html`<label>${label}<textarea rows="10" spellcheck="false" value=${text} onInput=${(e) => onText(e.currentTarget.value)}
    aria-invalid=${err ? 'true' : undefined}></textarea>${err ? html`<small class="qp-why">${err}</small>` : null}</label>`;
}

/** BookConfig text -> object for submission. Integers must already be decimal strings (JSON numbers are refused). */
function bookObject(text) {
  try {
    const v = JSON.parse(text);
    return v !== null && typeof v === 'object' ? v : null;
  } catch {
    return null;
  }
}

export function WizardPage({ strategyId = null }) {
  const snap = useSnapshot();
  const ri = useView('runtime_info');
  const catalog = useView('strategy_catalog');
  const [step, setStep] = useState(0);
  const [sid, setSid] = useState(strategyId ?? '');
  const [code, setCode] = useState({ wheel_sha256: '', entry_point: '', env_id: '' });
  const [wheel, setWheel] = useState('');
  const [paramsText, setParamsText] = useState('{}');
  const [bookText, setBookText] = useState('');
  const [hashes, setHashes] = useState({ params_hash: '', book_cfg_hash: '' });
  const [out, setOut] = useState({});
  const say = (k, v) => setOut((o) => ({ ...o, [k]: v }));
  // `qp deploy build-env --wheel` takes the wheelhouse file name; default it from the catalog entry with that sha256.
  const wheelName = wheel || ((Array.isArray(out.catalog?.result) ? out.catalog.result : []).find((w) => w.sha256 === code.wheel_sha256)?.wheel ?? '');
  const idOk = STRATEGY_ID_RE.test(sid);
  const cas = deployExpect(catalog, sid);
  const spec = { ...code, ...hashes };
  const field = (obj, set, k) => html`<label>${k} <input value=${obj[k]} onInput=${(e) => set({ ...obj, [k]: e.currentTarget.value })} /></label>`;
  const steps = [
    html`<div><label>strategy_id <input value=${sid} disabled=${strategyId !== null} onInput=${(e) => setSid(e.currentTarget.value)} aria-invalid=${sid && !idOk ? 'true' : undefined} /></label>
      <button type="button" class="secondary" onClick=${async () => say('catalog', (await getJson('/api/deploy/catalog')).body)}>读取制品目录</button>
      ${out.catalog?.code === 'E_DEPLOY_UNCONFIGURED' ? html`<p><${Placeholder} kind="NOT_WIRED" /> 部署工具未配置</p>` : null}
      ${field(code, setCode, 'wheel_sha256')} ${field(code, setCode, 'entry_point')}</div>`,
    html`<div><label>wheel <input value=${wheelName} onInput=${(e) => setWheel(e.currentTarget.value)} /></label> ${field(code, setCode, 'env_id')}
      <button type="button" class="secondary" onClick=${async () => { const r = await postJson('/api/deploy/jobs', { kind: 'build-env', request: { wheel: wheelName } }); say('build', r.body?.job?.job_id ?? r.body?.code); }}>构建环境</button>
      <p>${out.build ? `任务 ${out.build}` : ''}</p>
      ${snap.jobs.map((j) => html`<p><code>${j.job_id}</code> ${j.state} ${j.stage ?? ''}</p>`)}</div>`,
    html`<div><${JsonEditor} label="参数（JSON 原文直交校验，浏览器不重新序列化）" text=${paramsText} onText=${setParamsText} />
      <button type="button" class="secondary" onClick=${async () => { const r = await postJson('/api/deploy/check-params', { env_id: code.env_id, wheel_sha256: code.wheel_sha256, entry_point: code.entry_point, params_text: paramsText }); say('check', r.body); if (r.body?.result?.params_hash) setHashes({ ...hashes, params_hash: r.body.result.params_hash }); }}>校验参数</button>
      ${out.check?.code ? html`<p>${out.check.code}</p>` : null}
      ${field(hashes, setHashes, 'params_hash')}
      <p><${Placeholder} kind="NOT_WIRED" /> 参数表单生成（M1 使用 JSON 原文）</p></div>`,
    html`<div><${JsonEditor} label="BookConfig（整数写成十进制字符串）" text=${bookText} onText=${setBookText} />
      ${field(hashes, setHashes, 'book_cfg_hash')}</div>`,
    html`<div><button type="button" onClick=${async () => say('validate', (await postJson('/api/validate/strategy-spec', { strategy_id: sid, spec, params_canonical: paramsText, book_config: bookObject(bookText) })).body)}>校验（无副作用）</button>
      ${out.validate?.result ? html`<p><${StatusBadge} kind=${out.validate.result.valid ? 'STALE' : 'MANUAL_HOLD'} text=${out.validate.result.valid ? '校验通过（未登记）' : '校验失败'} /></p>
        <${Grid} rows=${[...out.validate.result.errors.map((e) => ({ t: '错误', e })), ...out.validate.result.warnings.map((e) => ({ t: '警告', e }))]} cols=${[{ key: 't', label: '类别' }, { key: 'e', label: '内容' }]} />` : out.validate ? html`<p>${out.validate.code}</p>` : null}</div>`,
    html`<div><${ActionButton} label="登记（strat_deploy）" block=${writeBlock(snap, ri) ?? (idOk ? cas.block : 'strategy_id 无效')} onClick=${async () => {
        const r = await submitWrite(snap, pageCtx(snap, ri), 'strat-deploy', `STRATEGY:${sid}`, { strategy_id: sid, expected_latest_generation: cas.latest, spec, params_canonical: paramsText, book_config: bookObject(bookText) }, `登记 ${sid}`);
        say('deploy', r.body?.result ?? r.body); }} />
      ${out.deploy?.generation ? html`<p><span class="qp-intent" data-intent="RUNNING">已登记 #${out.deploy.generation}</span></p>` : null}</div>`,
    html`<div><${ActionButton} label="激活（strat_switch）" danger=${true} block=${writeBlock(snap, ri, { caps: ['scoped_writes', 'switch_cas'] }) ?? (out.deploy?.generation ? cas.block : '先登记')} onClick=${async () => {
        const r = await submitWrite(snap, pageCtx(snap, ri), 'strat-switch', `STRATEGY:${sid}`, { strategy_id: sid, target_generation: out.deploy.generation, expected_active_generation: cas.active, expected_book_ver: cas.bookVer }, `激活 ${sid}`);
        say('switch', r.cls); }} /> <small>可稍后在策略详情页激活</small></div>`,
    html`<div><p>启动请在策略详情页确认（今日已过的定点触发不补）。</p><a role="button" class="secondary" href=${idOk ? strategyHref(sid) : '/strategies'}>前往策略详情</a></div>`,
  ];
  return html`<${Page} title=${strategyId === null ? '新建策略' : `登记新代次：${strategyId}`}>
    <ol class="qp-steps" data-testid="wizard-steps">${STEPS.map((s, i) => html`<li data-step=${String(i + 1)} data-step-state=${i < step ? 'done' : i === step ? 'current' : 'todo'}>
      <button type="button" class="secondary outline" disabled=${i > step} onClick=${() => setStep(i)}>${i < step ? '●' : i === step ? '◉' : '○'} ${s}</button></li>`)}</ol>
    <${Panel} title=${`第 ${step + 1}/8 步：${STEPS[step]}`}>
      ${steps[step]}
      <p><button type="button" class="secondary" disabled=${step === 0} onClick=${() => setStep(step - 1)}>上一步</button>
        <button type="button" disabled=${step === 7 || (step === 0 && !idOk)} onClick=${() => setStep(step + 1)}>下一步</button></p>
    </${Panel}>
  </${Page}>`;
}
