import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function AccountsPage() {
  return (
    <RoutePlaceholder
      eyebrow="账户与门控"
      title="账户与交易门"
      sub="账户交易门、屏障、冻结与对账基线。"
      views={['account_gates', 'barriers', 'baselines', 'book_ledger']}
    />
  );
}
