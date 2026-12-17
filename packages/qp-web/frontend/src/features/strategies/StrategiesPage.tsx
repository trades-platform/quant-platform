import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function StrategiesPage() {
  return (
    <RoutePlaceholder
      eyebrow="策略与代次"
      title="策略列表"
      sub="策略进程、当前代次与上次运行清单（串行恢复）。"
      views={['strategy_catalog', 'strategy_sessions', 'operations?active_only=true']}
    />
  );
}
