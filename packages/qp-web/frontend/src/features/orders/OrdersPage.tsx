import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function OrdersPage() {
  return (
    <RoutePlaceholder
      eyebrow="委托与队列"
      title="订单与队列"
      sub="活动单、未知委托与风控队列。"
      views={['open_intents', 'risk_and_queues', 'activity']}
    />
  );
}
