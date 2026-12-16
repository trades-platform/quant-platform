import { html } from '../lib/preact.js';
import { fmtTsUs } from '../lib/time.js';
import { Card } from '../ui/card.js';
import { StatusBadge } from '../ui/status.js';
import { STATUS_KINDS } from '../lib/status-kinds.js';
import { Page, PendingCard } from './common.js';

function IdentityCard({ meta }) {
  const web = meta?.web;
  return html`<${Card} title="控制台身份" stale=${meta === null} testid="card-identity">
    <table class="qp-grid">
      <tbody>
        <tr><th>web_ver</th><td class="qp-ident">${web?.web_ver ?? '—'}</td></tr>
        <tr><th>build_id</th><td class="qp-ident" title=${web?.build_id ?? ''}>${web ? `${web.build_id.slice(0, 12)}…` : '—'}</td></tr>
        <tr><th>web_instance</th><td class="qp-ident">${web?.web_instance ?? '—'}</td></tr>
        <tr><th>启动于</th><td class="num">${fmtTsUs(web?.started_us ?? null)}</td></tr>
      </tbody>
    </table>
  </${Card}>`;
}

export function OverviewPage({ conn }) {
  return html`<${Page} title="总览">
    <${IdentityCard} meta=${conn.meta} />
    <${PendingCard} title="泳道：策略 → L2 → 会话 → 账户" view="runtime_info" />
    <${PendingCard} title="异常优先" view="account_gates · barriers · operations" />
    <${Card} title="状态图例" testid="card-legend">
      <p>${Object.keys(STATUS_KINDS).map((k) => html`<${StatusBadge} kind=${k} /> `)}</p>
    </${Card}>
  </${Page}>`;
}
