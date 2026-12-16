import { html, useState } from '../lib/preact.js';
import { cmpDec } from '../lib/decimal.js';
import { fmtTsUs } from '../lib/time.js';
import { viewKey } from '../lib/viewkey.js';
import { Card, Panel } from '../ui/card.js';
import { Grid } from '../ui/grid.js';
import { Num } from '../ui/num.js';
import { StatusBadge } from '../ui/status.js';
import { useView } from '../ui/context.js';
import { Page } from './common.js';

const MAX_ACCOUNTS = 16;

function AccountIntents({ accountId }) {
  const v = useView(viewKey('open_intents', { account_id: accountId }));
  const d = v.data;
  return html`<${Card} title=${`活动单 · ${accountId}`} v=${v}>
    ${d ? html`<p>已加载 <span class="num">${d.items.length}</span> / 总数 <span class="num">${d.total ?? '—'}</span>
      ${d.truncated === true ? html` <${StatusBadge} kind="STALE" text="已截断" />` : d.truncated === null ? html` <${StatusBadge} kind="UNOBSERVED" text="完整性未知" />` : null}</p>` : null}
    <${Grid} rows=${d?.items} stale=${v.state === 'STALE'} cols=${[
      { key: 'dispatch_state', label: '派发', render: (r) => r.dispatch_state === 'UNKNOWN' ? html`<${StatusBadge} kind="UNKNOWN" />` : r.dispatch_state },
      { key: 'gateway_state', label: '柜台' }, { key: 'cancel_state', label: '撤单' }, { key: 'symbol', label: '标的' },
      { key: 'side', label: '方向', render: (r) => (r.side === 'BUY' ? '▲ 买' : r.side === 'SELL' ? '▼ 卖' : r.side) },
      { key: 'qty', label: '数量', num: true, render: (r) => html`<${Num} v=${r.qty} />` },
      { key: 'filled_qty', label: '已成', num: true },
      { key: 'price_e4', label: '价格', num: true, render: (r) => html`<${Num} kind="price" v=${r.price_e4} />` },
      { key: 'owner', label: '归属', render: (r) => `${r.strategy_id}/${r.book}/#${r.generation}/${r.target_id}` },
      { key: 'cid', label: 'cid' }, { key: 'created_us', label: '创建', render: (r) => fmtTsUs(r.created_us) },
    ]} />
  </${Card}>`;
}

export function OrdersPage() {
  const gates = useView('account_gates');
  const rq = useView('risk_and_queues');
  const [tab, setTab] = useState('orders');
  const activity = useView(viewKey('activity', { kind: tab }));
  const accounts = (gates.data?.items ?? []).slice().sort((a, b) => cmpDec(b.unknown_cnt, a.unknown_cnt));
  const [chosen, setChosen] = useState(null);
  const shown = (chosen ?? accounts.slice(0, MAX_ACCOUNTS).map((a) => a.account_id)).slice(0, MAX_ACCOUNTS);
  const notShown = accounts.length - shown.length;
  return html`<${Page} title="订单">
    <p><strong>这里没有撤单按钮</strong>：撤单通过策略停止、目标撤回或带撤单暂停完成。</p>
    <${Panel} title="账户选择">
      ${accounts.map((a) => html`<label class="qp-inline"><input type="checkbox" checked=${shown.includes(a.account_id)}
        onChange=${(e) => { const s = new Set(shown); if (e.currentTarget.checked) s.add(a.account_id); else s.delete(a.account_id); setChosen([...s]); }} /> ${a.account_id}</label>`)}
      ${notShown > 0 ? html`<p><${StatusBadge} kind="STALE" text=${`部分覆盖：${notShown} 个账户未展开`} /></p>` : null}
    </${Panel}>
    ${shown.map((id) => html`<${AccountIntents} key=${id} accountId=${id} />`)}
    <${Card} title="P0–P3 撤单队列与令牌桶" v=${rq}>
      <${Grid} rows=${rq.data?.queues} cols=${[
        { key: 'account_id', label: '账户' }, { key: 'p0', label: 'P0', num: true }, { key: 'p1', label: 'P1', num: true },
        { key: 'p2', label: 'P2', num: true }, { key: 'p3', label: 'P3', num: true },
        { key: 'tokens_e4', label: '令牌', num: true, render: (q) => html`<${Num} kind="e4" v=${q.tokens_e4} />` },
      ]} />
      ${(rq.data?.fee_overflow_accounts ?? []).length > 0 ? html`<p><${StatusBadge} kind="MANUAL_HOLD" text=${`费用溢出：${rq.data.fee_overflow_accounts.join(', ')}`} /></p>` : null}
    </${Card}>
    <nav class="qp-tabs" aria-label="活动类型">${['orders', 'trades', 'targets'].map((k) => html`<button type="button" class=${tab === k ? '' : 'secondary outline'} aria-pressed=${String(tab === k)} onClick=${() => setTab(k)}>${{ orders: '最近委托', trades: '最近成交', targets: '最近目标' }[k]}</button>`)}</nav>
    <${Card} title="最近活动（首页随事件更新）" v=${activity}>
      <${Grid} rows=${activity.data?.items} cols=${[
        { key: 'ts_us', label: '时间', render: (r) => fmtTsUs(r.ts_us) }, { key: 'account_id', label: '账户' },
        { key: 'owner', label: '归属', render: (r) => `${r.strategy_id}/${r.book}/#${r.generation}/${r.target_id}` },
        { key: 'symbol', label: '标的' }, { key: 'summary', label: '摘要' },
      ]} />
    </${Card}>
  </${Page}>`;
}
