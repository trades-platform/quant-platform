import { html, useState } from '../lib/preact.js';
import { cmpDec } from '../lib/decimal.js';
import { fmtTsUs } from '../lib/time.js';
import { viewKey } from '../lib/viewkey.js';
import { cliBarrierClose } from '../lib/cli.js';
import { accountHref } from '../lib/router.js';
import { Card } from '../ui/card.js';
import { Grid } from '../ui/grid.js';
import { Num } from '../ui/num.js';
import { StatusBadge } from '../ui/status.js';
import { CliBlock, ConfirmDialog } from '../ui/dialog.js';
import { useSnapshot, useView } from '../ui/context.js';
import { pageCtx, submitWrite } from '../ui/writes.js';
import { ActionButton, GateBadge, NotWired, Page, isOpenBarrier, writeBlock } from './common.js';

const domainKey = (d) => (d ? `${d.broker_id}/${d.gateway_id}/${d.identity}` : null);

/** D-2: side-by-side only when (domain, account_id, segment) are all known and equal. */
export function groupDiagnostics(barriers, watermarks, marks) {
  const groups = new Map();
  const unknown = { barriers: [], watermarks: [], marks: [] };
  const put = (row, kind, seg) => {
    const dk = domainKey(row.domain);
    if (dk === null || seg === null || seg === undefined) { unknown[kind].push(row); return; }
    const k = `${dk}|${row.account_id}|${seg}`;
    if (!groups.has(k)) groups.set(k, { key: k, barriers: [], watermarks: [], marks: [] });
    groups.get(k)[kind].push(row);
  };
  for (const b of barriers) put(b, 'barriers', b.segment);
  for (const w of watermarks) put(w, 'watermarks', w.segment);
  for (const m of marks) put(m, 'marks', m.segment);
  return { groups: [...groups.values()], unknown };
}

function FreezeDialog({ accountId, ri, onClose }) {
  const snap = useSnapshot();
  const [symbol, setSymbol] = useState('');
  const sym = symbol.trim();
  const symOk = sym === '' || /^[0-9]{6}\.(SH|SZ)$/.test(sym);
  const scope = sym === '' ? `ACCOUNT:${accountId}` : `SYMBOL:${accountId}:${sym}`;
  return html`<${ConfirmDialog} title=${`冻结 ${sym || accountId}`} blockedWhy=${symOk ? writeBlock(snap, ri, { allowStale: true, allowDraining: true }) : '标的代码无效'}
      onClose=${onClose} reason=${false}
      onConfirm=${async () => { await submitWrite(snap, pageCtx(snap, ri), 'freeze', scope,
        sym === '' ? { account_id: accountId, reason: 'OPERATOR' } : { account_id: accountId, symbol: sym, reason: 'OPERATOR' }, `冻结 ${scope}`); onClose(); }}>
    <label>标的（留空 = 整个账户）<input value=${symbol} placeholder="600519.SH" onInput=${(e) => setSymbol(e.currentTarget.value)} /></label>
    <p>范围 <code>${scope}</code>。新单门关闭；解冻只能走 CLI（${sym ? 'unfreeze' : 'barrier-close'}，需柜台证据）。</p>
  </${ConfirmDialog}>`;
}

export function AccountsPage({ onNavigate }) {
  const gates = useView('account_gates');
  const cfg = useView('platform_config');
  const capOf = (id) => (cfg.data?.accounts ?? []).find((a) => a.account_id === id)?.capital_cap_e4 ?? null;
  return html`<${Page} title="账户">
    <${Card} title="交易门与就绪度" v=${gates} testid="card-accounts">
      <${Grid} rows=${gates.data?.items} stale=${gates.state === 'STALE'} cols=${[
        { key: 'account_id', label: '账户', render: (g) => html`<a href=${accountHref(g.account_id)} onClick=${onNavigate}>${g.account_id}</a>` },
        { key: 'account_type', label: '类型' },
        { key: 'gate', label: '交易门', render: (g) => html`<${GateBadge} open=${g.gate_open} />` },
        { key: 'readiness', label: '就绪度' },
        { key: 'open_barriers', label: '屏障', num: true },
        { key: 'unknown_cnt', label: 'UNKNOWN', num: true, render: (g) => cmpDec(g.unknown_cnt, '0') > 0 ? html`<${StatusBadge} kind="UNKNOWN" text=${g.unknown_cnt} />` : g.unknown_cnt },
        { key: 'cap', label: '资本上限', num: true, render: (g) => html`<${Num} kind="e4" v=${capOf(g.account_id)} />` },
        { key: 'reasons', label: '原因', render: (g) => g.reasons.join(', ') || '—' },
      ]} />
    </${Card}>
  </${Page}>`;
}

export function AccountPage({ accountId }) {
  const snap = useSnapshot();
  const ri = useView('runtime_info');
  const gates = useView(viewKey('account_gates', { account_id: accountId }));
  const bars = useView('barriers');
  const ledger = useView(viewKey('book_ledger', { account_id: accountId }));
  const detail = useView('ledger_detail');
  const intents = useView(viewKey('open_intents', { account_id: accountId }));
  const [freeze, setFreeze] = useState(false);
  const g = gates.data?.items?.[0] ?? null;
  const mine = (rows) => (rows ?? []).filter((r) => r.account_id === accountId);
  const diag = bars.data ? groupDiagnostics(mine(bars.data.barriers), mine(bars.data.watermarks), mine(bars.data.replay_marks)) : null;
  const unalloc = mine(detail.data?.unallocated);
  return html`<${Page} title=${`账户 ${accountId}`}>
    <${Card} title="交易门" v=${gates} actions=${html`<${ActionButton} label="冻结…" block=${writeBlock(snap, ri, { allowStale: true, allowDraining: true })} onClick=${() => setFreeze(true)} />`}>
      ${g ? html`<p><${GateBadge} open=${g.gate_open} /> 就绪度 <code>${g.readiness}</code> · UNKNOWN <span class="num">${g.unknown_cnt}</span>
        · 原因 ${g.reasons.join(', ') || '—'}</p>
        ${cmpDec(g.unknown_cnt, '0') > 0 ? html`<p><${StatusBadge} kind="UNKNOWN" text="账户新单门已即时关闭；30s/60s 只是告警升级" /></p>` : null}` : null}
    </${Card}>
    <${Card} title="屏障（当前）" v=${bars}>
      <${Grid} rows=${mine(bars.data?.barriers)} cols=${[
        { key: 'barrier_id', label: '#', num: true }, { key: 'scope', label: '范围', render: (b) => b.scope_level === 'SYMBOL' ? b.symbol : '账户' },
        { key: 'state', label: '状态', render: (b) => html`<${StatusBadge} kind=${b.state === 'MANUAL_HOLD' ? 'MANUAL_HOLD' : b.state === 'VERIFIED' ? 'DISABLED' : 'STALE'} text=${isOpenBarrier(b) ? b.state : `${b.state}（已闭合）`} />` },
        { key: 'state_ver', label: 'state_ver', num: true }, { key: 'reason', label: '原因' },
        { key: 'created_us', label: '创建', render: (b) => fmtTsUs(b.created_us) },
        { key: 'cli', label: '关闭（仅 CLI）', render: (b) => isOpenBarrier(b) ? html`<${CliBlock} command=${cliBarrierClose(b)} />` : '—' },
      ]} />
      ${diag ? html`<h3>回放标记与水位（按 domain / 账户 / 段对照）</h3>
        ${diag.groups.map((gr) => html`<div class="qp-group" data-group=${gr.key}><p><code>${gr.key}</code></p>
          <${Grid} rows=${gr.marks} cols=${[{ key: 'trusted_origin', label: 'trusted_origin（合取结果）', render: (m) => (m.trusted_origin ? '✔' : '✖') }, { key: 'cursor_seq', label: 'cursor', num: true }, { key: 'recorded_us', label: '记录', render: (m) => fmtTsUs(m.recorded_us) }]} />
          <${Grid} rows=${gr.watermarks} cols=${[{ key: 'verified_seq', label: '当前 verified', num: true }, { key: 'replay_head_seq', label: 'replay head', num: true }, { key: 'observe_all', label: 'observe_all（当前）', render: (w) => (w.observe_all === null ? '—' : String(w.observe_all)) }]} />
        </div>`)}
        ${diag.unknown.barriers.length + diag.unknown.watermarks.length + diag.unknown.marks.length > 0
          ? html`<p><${StatusBadge} kind="UNOBSERVED" text=${`域/段未知 ${diag.unknown.barriers.length + diag.unknown.watermarks.length + diag.unknown.marks.length} 行：不做并排对照`} /></p>` : null}
        <${NotWired} what="trusted_origin 历史 4 项逐项判定" />` : null}
    </${Card}>
    <${Card} title="子账本与 UNALLOCATED" v=${ledger}>
      <${Grid} rows=${ledger.data?.cash_rows} cols=${[
        { key: 'strategy_id', label: '策略' }, { key: 'book', label: 'book' },
        { key: 'settled_cash_e4', label: '结算现金', num: true, render: (r) => html`<${Num} kind="e4" v=${r.settled_cash_e4} />` },
        { key: 'reserved_cash_e4', label: '预占', num: true, render: (r) => html`<${Num} kind="e4" v=${r.reserved_cash_e4} />` },
        { key: 'pending_fill_cash_e4', label: '待成交', num: true, render: (r) => html`<${Num} kind="e4" v=${r.pending_fill_cash_e4} />` },
      ]} />
      <${Grid} rows=${ledger.data?.position_rows} cols=${[
        { key: 'strategy_id', label: '策略' }, { key: 'symbol', label: '标的' }, { key: 'total_qty', label: '总量', num: true },
        { key: 'yesterday_sellable_qty', label: '昨可卖', num: true }, { key: 'reserved_sell_qty', label: '预占卖', num: true },
        { key: 'avg_cost_e4', label: '均价', num: true, render: (r) => html`<${Num} kind="price" v=${r.avg_cost_e4} />` },
      ]} />
      <p>UNALLOCATED：${unalloc.length === 0 ? '无' : unalloc.map((u) => html`<${Num} kind="e4" v=${u.cash_delta_e4} /> `)}</p>
      <${NotWired} what="柜台物理资产（子账本合计、UNALLOCATED 各自标明来源，绝不反推物理值）" />
    </${Card}>
    <${Card} title="活动单" v=${intents}>
      ${intents.data?.truncated === null ? html`<p><${StatusBadge} kind="UNOBSERVED" text="完整性未知" /></p>` : null}
      <${Grid} rows=${intents.data?.items} cols=${[
        { key: 'cid', label: 'cid' }, { key: 'strategy_id', label: '策略' }, { key: 'symbol', label: '标的' }, { key: 'side', label: '方向' },
        { key: 'qty', label: '数量', num: true, render: (r) => html`<${Num} v=${r.qty} />` }, { key: 'filled_qty', label: '已成', num: true },
        { key: 'dispatch_state', label: '派发', render: (r) => r.dispatch_state === 'UNKNOWN' ? html`<${StatusBadge} kind="UNKNOWN" />` : r.dispatch_state },
      ]} />
    </${Card}>
    ${freeze ? html`<${FreezeDialog} accountId=${accountId} ri=${ri} onClose=${() => setFreeze(false)} />` : null}
  </${Page}>`;
}
