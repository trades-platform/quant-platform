import { html } from '../lib/preact.js';
import { Page, PendingCard } from './common.js';

export function AccountsPage() {
  return html`<${Page} title="账户">
    <${PendingCard} title="交易门与屏障" view="account_gates · barriers" />
  </${Page}>`;
}

export function AccountPage({ accountId }) {
  return html`<${Page} title=${`账户 ${accountId}`}>
    <${PendingCard} title="交易门" view="account_gates" />
    <${PendingCard} title="屏障" view="barriers" />
    <${PendingCard} title="子账本与 UNALLOCATED" view="ledger_detail" />
  </${Page}>`;
}

export function OrdersPage() {
  return html`<${Page} title="订单">
    <p>这里没有撤单按钮；撤单通过策略停止、目标撤回或带撤单暂停完成。</p>
    <${PendingCard} title="活动单" view="open_intents" />
    <${PendingCard} title="P0–P3 队列与令牌桶" view="risk_and_queues" />
    <${PendingCard} title="最近成交与目标" view="activity" />
  </${Page}>`;
}

export function ModulesPage() {
  return html`<${Page} title="内部模块">
    <${PendingCard} title="L2 / Journal / 会话 / qp-data / L3" view="runtime_info" />
    <${PendingCard} title="qp-data 订阅者" view="data_subscribers" />
  </${Page}>`;
}

export function ControlPage() {
  return html`<${Page} title="运维">
    <${PendingCard} title="暂停" view="risk_and_queues" />
    <${PendingCard} title="停机" view="runtime_info" />
    <${PendingCard} title="长动作" view="operations" />
    <${PendingCard} title="审计尾部" view="audit_tail" />
    <${PendingCard} title="制品与环境" view="env_refs" />
  </${Page}>`;
}

export function NotFoundPage({ path }) {
  return html`<${Page} title="未找到页面">
    <p class="qp-ident">${path}</p>
    <p><a href="/">返回总览</a></p>
  </${Page}>`;
}
