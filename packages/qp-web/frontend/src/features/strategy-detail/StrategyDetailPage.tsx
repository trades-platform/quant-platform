import { ArrowLeft } from 'lucide-react';
import { Link, useSearchParams } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';
import { useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs';
import { UiIcon } from '@/components/ui/UiIcon';
import { fmtTsUs } from '@/lib/time';

import { GenerationsSection } from './GenerationsSection';
import { GuardsSection } from './GuardsSection';
import { OverviewSection, type DetailTab } from './OverviewSection';
import { RunSection } from './RunSection';
import { SectionBoundary } from './SectionBoundary';
import { StrategyHeader } from './StrategyHeader';
import { TargetsSection } from './TargetsSection';
import { useStrategyActions } from './useStrategyActions';
import { useStrategyDetail } from './useStrategyDetail';

const TABS: readonly { value: DetailTab; label: string }[] = [
  { value: 'overview', label: '概览' },
  { value: 'targets', label: '目标与交易' },
  { value: 'versions', label: '版本' },
  { value: 'runtime', label: '运行与审计' },
];

/** `?tab=` selects the tab; absent or unknown values fall back to the overview. */
export function parseDetailTab(raw: string | null): DetailTab {
  return TABS.find((t) => t.value === raw)?.value ?? 'overview';
}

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
  const [params, setParams] = useSearchParams();
  const tab = parseDetailTab(params.get('tab'));
  const onTab = (value: string) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (value === 'overview') next.delete('tab');
        else next.set('tab', value);
        return next;
      },
      { replace: true },
    );

  if (d.notFound) return <StrategyNotFound strategyId={strategyId} />;

  return (
    <>
      <DetailMasthead strategyId={strategyId} />
      <SectionBoundary label="状态与操作">
        <StrategyHeader d={d} actions={actions} />
      </SectionBoundary>
      <Tabs value={tab} onValueChange={onTab}>
        <TabsList aria-label={`策略 ${strategyId} 分区`}>
          {TABS.map((t) => (
            <TabsTrigger key={t.value} value={t.value} data-testid={`strategy-tab-${t.value}`}>
              {t.label}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value="overview">
          <SectionBoundary label="概览">
            <OverviewSection d={d} onTab={onTab} />
          </SectionBoundary>
        </TabsContent>
        <TabsContent value="targets">
          <SectionBoundary label="运行目标与子账本">
            <TargetsSection d={d} />
          </SectionBoundary>
        </TabsContent>
        <TabsContent value="versions">
          <SectionBoundary label="代次与差异">
            <GenerationsSection d={d} actions={actions} />
          </SectionBoundary>
        </TabsContent>
        <TabsContent value="runtime">
          <div className="qp-stack">
            <ViewFrame {...frame}>
              <p className="m-0 text-xs text-[var(--fg-3)]" data-testid="catalog-sample">
                策略目录样本 {fmtTsUs(d.catalog.meta?.as_of_us)} · 范围 <code className="font-mono">{d.scopeKey}</code>
                {d.cat ? (
                  <>
                    {' '}
                    · desired_ver <span className="font-mono">{d.cat.desired_ver ?? '—'}</span> · book_ver{' '}
                    <span className="font-mono">{d.cat.book_ver ?? '—'}</span>
                  </>
                ) : null}
              </p>
            </ViewFrame>
            <SectionBoundary label="触发计划与运行会话">
              <RunSection d={d} />
            </SectionBoundary>
            <SectionBoundary label="暂停、屏障与审计">
              <GuardsSection d={d} />
            </SectionBoundary>
          </div>
        </TabsContent>
      </Tabs>
      {actions.dialog}
    </>
  );
}

function DetailMasthead({ strategyId }: { strategyId: string }) {
  return (
    <PageMasthead
      eyebrow={
        <Link to="/strategies" className="qp-section-link">
          策略与代次
        </Link>
      }
      title={`策略 ${strategyId}`}
    />
  );
}

/**
 * `/strategies/:id` and `/strategies/@:id`: a pinned state/actions header over four `?tab=` tabs (overview, targets &
 * ledger, versions, runtime & audit), or a clean not-found view once the live catalog proves absence.
 */
export function StrategyDetailPage({ strategyId }: { strategyId: string }) {
  return (
    <section aria-label={`策略 ${strategyId}`} className="flex flex-col gap-4">
      <SectionBoundary label="策略详情" head={<DetailMasthead strategyId={strategyId} />}>
        <DetailBody strategyId={strategyId} />
      </SectionBoundary>
    </section>
  );
}
