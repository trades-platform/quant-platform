import { RoutePlaceholder } from '@/components/domain/RoutePlaceholder';

export function AccountDetailPage({ accountId }: { accountId: string }) {
  return (
    <RoutePlaceholder
      eyebrow={`账户与门控 / ${accountId}`}
      title={`账户 ${accountId}`}
      sub="交易门、子账本余额、活动单与屏障。"
      views={['account_gates', 'barriers', 'ledger_detail', 'open_intents']}
    />
  );
}
