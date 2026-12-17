import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function ControlPage() {
  return (
    <RoutePlaceholder
      eyebrow="运维控制"
      title="运维控制"
      sub="暂停登记册、停机轮次、长动作、审计尾部与 CLI 专属操作。"
      views={['risk_and_queues', 'barriers', 'operations', 'audit_tail', 'env_refs']}
    />
  );
}
