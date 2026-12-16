import { html } from '../lib/preact.js';
import { STRATEGY_NEW_HREF } from '../lib/router.js';
import { Page, PendingCard } from './common.js';

export function StrategiesPage({ onNavigate }) {
  return html`<${Page} title="策略">
    <p><a role="button" href=${STRATEGY_NEW_HREF} onClick=${onNavigate}>新建策略</a></p>
    <${PendingCard} title="上次运行清单" view="strategy_catalog" />
    <${PendingCard} title="策略列表（期望 / 进程 / 旧单 三态分列）" view="strategy_catalog · strategy_sessions" />
  </${Page}>`;
}

export function StrategyPage({ strategyId }) {
  return html`<${Page} title=${`策略 ${strategyId}`}>
    <${PendingCard} title="运行" view="strategy_sessions" />
    <${PendingCard} title="代次" view="strategy_generations" />
    <${PendingCard} title="当前目标" view="target_detail" />
    <${PendingCard} title="子账本与活动单" view="ledger_detail" />
    <${PendingCard} title="审计" view="audit_tail" />
  </${Page}>`;
}

const WIZARD_STEPS = Object.freeze(['选代码', '备环境', '填参数', '配 book', '校验', '登记', '激活', '启动']);

export function WizardPage({ strategyId = null }) {
  const title = strategyId === null ? '新建策略' : `登记新代次：${strategyId}`;
  return html`<${Page} title=${title}>
    <ol class="qp-steps" data-testid="wizard-steps">
      ${WIZARD_STEPS.map((s, i) => html`<li data-step=${String(i + 1)}>○ ${s}</li>`)}
    </ol>
    <${PendingCard} title="制品目录" view="deploy/catalog" />
  </${Page}>`;
}
