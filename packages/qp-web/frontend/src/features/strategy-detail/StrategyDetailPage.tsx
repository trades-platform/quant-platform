import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function StrategyDetailPage({ strategyId }: { strategyId: string }) {
  return (
    <RoutePlaceholder
      eyebrow={`策略与代次 / ${strategyId}`}
      title={`策略 ${strategyId}`}
      sub="进程、运行目标、代次差异与相关审计。"
      views={['strategy_catalog', 'strategy_sessions', 'strategy_generations', 'target_detail']}
    />
  );
}
