import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export type StrategyWizardPageProps = { readonly mode: 'new' } | { readonly mode: 'deploy'; readonly strategyId: string };

export function StrategyWizardPage(props: StrategyWizardPageProps) {
  const isNew = props.mode === 'new';
  return (
    <RoutePlaceholder
      eyebrow={isNew ? '策略与代次 / 新建' : `策略与代次 / ${props.strategyId} / 登记新代次`}
      title={isNew ? '新建策略向导' : `登记新代次 · ${props.strategyId}`}
      sub="八步向导：制品、环境构建、触发计划、参数、账本配置、校验、登记与启动；草稿恢复后永不自动发送。"
      views={['strategy_catalog', 'env_refs', 'platform_config']}
    />
  );
}
