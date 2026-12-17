import { ArrowLeft, FilePlus2 } from 'lucide-react';
import { Link } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';
import { useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { UiIcon } from '@/components/ui/UiIcon';
import { strategyDeployHref } from '@/lib/domain';
import { fmtTsUs } from '@/lib/time';

import { GenerationsSection } from './GenerationsSection';
import { GuardsSection } from './GuardsSection';
import { RunSection } from './RunSection';
import { SectionBoundary } from './SectionBoundary';
import { SummarySection } from './SummarySection';
import { TargetsSection } from './TargetsSection';
import { useStrategyActions } from './useStrategyActions';
import { useStrategyDetail } from './useStrategyDetail';

function StrategyNotFound({ strategyId }: { strategyId: string }) {
  return (
    <section aria-label="未找到策略" data-testid="strategy-not-found">
      <PageMasthead
        eyebrow="策略与代次"
        title="未找到策略"
        sub={
          <>
            策略 <code className="font-mono">{strategyId}</code> 不在策略目录中（strategy_catalog 实时快照已确认）。
          </>
        }
        actions={
          <Link to="/strategies" className="qp-btn" data-variant="primary">
            <UiIcon icon={ArrowLeft} size={16} />
            <span>返回策略列表</span>
          </Link>
        }
      />
    </section>
  );
}

function DetailBody({ strategyId }: { strategyId: string }) {
  const d = useStrategyDetail(strategyId);
  const actions = useStrategyActions(d);
  const frame = useViewFrame(d.catalog);

  if (d.notFound) return <StrategyNotFound strategyId={strategyId} />;

  return (
    <>
      <DetailMasthead strategyId={strategyId} />
      <ViewFrame {...frame}>
        <p className="m-0 text-xs text-[var(--fg-3)]">
          策略目录样本 {fmtTsUs(d.catalog.meta?.as_of_us)} · 范围 <code className="font-mono">{d.scopeKey}</code>
        </p>
      </ViewFrame>
      <SectionBoundary label="概要与生命周期">
        <SummarySection d={d} actions={actions} />
      </SectionBoundary>
      <SectionBoundary label="代次与差异">
        <GenerationsSection d={d} actions={actions} />
      </SectionBoundary>
      <SectionBoundary label="触发计划与运行会话">
        <RunSection d={d} />
      </SectionBoundary>
      <SectionBoundary label="运行目标与子账本">
        <TargetsSection d={d} />
      </SectionBoundary>
      <SectionBoundary label="暂停、屏障与审计">
        <GuardsSection d={d} />
      </SectionBoundary>
      {actions.dialog}
    </>
  );
}

function DetailMasthead({ strategyId }: { strategyId: string }) {
  return (
    <PageMasthead
      eyebrow={
        <>
          <Link to="/strategies" className="qp-section-link">
            策略与代次
          </Link>{' '}
          / {strategyId}
        </>
      }
      title={`策略 ${strategyId}`}
      sub="生命周期、代次差异、触发计划、运行目标与相关审计。"
      actions={
        <Link to={strategyDeployHref(strategyId)} className="qp-btn">
          <UiIcon icon={FilePlus2} size={16} />
          <span>登记新代次</span>
        </Link>
      }
    />
  );
}

/** `/strategies/:id` and `/strategies/@:id`: five sections, or a clean not-found view once the live catalog proves absence. */
export function StrategyDetailPage({ strategyId }: { strategyId: string }) {
  return (
    <section aria-label={`策略 ${strategyId}`} className="flex flex-col gap-5">
      <SectionBoundary label="策略详情" head={<DetailMasthead strategyId={strategyId} />}>
        <DetailBody strategyId={strategyId} />
      </SectionBoundary>
    </section>
  );
}
