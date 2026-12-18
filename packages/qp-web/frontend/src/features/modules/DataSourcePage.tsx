import { ArrowRight, Gauge, RadioTower } from 'lucide-react';
import { Link, useSearchParams } from 'react-router';

import { KeyValueList } from '@/components/domain/KeyValueList';
import { Num } from '@/components/domain/Num';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/Tabs';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { DATA_MODULE_HREF } from '@/lib/domain';
import { fmtTsUs } from '@/lib/time';
import type { RuntimeInfoData } from '@/types/wire';

import { HistoryTab, LiveTab, StagingTab, type DeepLink } from './cacheTabs';
import { DataMaintLog } from './DataMaintLog';
import { DataMaintPanel } from './DataMaintPanel';
import { SourceRole, SourceStatus } from './sourceColumns';
import { SourceCapsRows, summaryLine, SummaryPanel, SummaryRefresh } from './summaryPanels';
import { SUMMARY_REFRESH_MS, useDataSummary, type DataSummaryState } from './useDataSummary';

const TABS = [
  { value: 'overview', label: '概览' },
  { value: 'history', label: '历史缓存' },
  { value: 'live', label: '当日实时' },
  { value: 'staging', label: '暂存与前缀' },
  { value: 'ops', label: '手动维护' },
] as const;

type SourceTab = (typeof TABS)[number]['value'];

function parseTab(raw: string | null): SourceTab {
  return TABS.find((t) => t.value === raw)?.value ?? 'overview';
}

function SourceOverview({ sourceId }: { sourceId: string }) {
  const slot = useView<RuntimeInfoData>('runtime_info');
  const d = slot.data;
  const frame = useViewFrame(slot);
  const s = d?.data.sources.find((x) => x.source_id === sourceId);
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="source-overview"
      title={
        <>
          <UiIcon icon={RadioTower} size={16} />
          <span>行情源概览</span>
        </>
      }
      actions={
        <Link to={DATA_MODULE_HREF} className="qp-section-link" data-testid="link-read-through">
          <span>去 qp-data 内部页做读穿查询</span>
          <UiIcon icon={ArrowRight} size={14} />
        </Link>
      }
    >
      {d ? (
        s ? (
          <KeyValueList
            testId="source-health"
            rows={[
              ['源', <code>{s.source_id}</code>],
              ['角色', <SourceRole source={s} />],
              ['状态', <SourceStatus source={s} />],
              ['src_gen', <Num value={s.src_gen ?? null} />],
              ['延迟 ms', <Num value={s.lag_ms} />],
              ['重连', <Num value={s.reconnects ?? null} />],
              ['订阅标的', <Num value={s.subscribed_symbols ?? null} />],
              ['最近接收', <span className="qp-ts">{fmtTsUs(s.last_recv_us)}</span>],
              ['最近错误', s.last_error ?? null],
            ]}
          />
        ) : (
          <div data-testid="source-unreported">
            <p className="qp-module-quiet">qp-data 未报告该行情源（可能已重启、已换源或 qp-data 未运行）</p>
            <Link to={DATA_MODULE_HREF} className="qp-section-link">
              返回 qp-data 内部页
            </Link>
          </div>
        )
      ) : null}
    </ViewFrame>
  );
}

function SourceMaintTab({ sourceId, summary }: { sourceId: string; summary: DataSummaryState }) {
  return (
    <div className="qp-stack">
      <DataMaintPanel sourceId={sourceId} summary={summary} />
      <DataMaintLog summary={summary} sourceId={sourceId} testId="source-maint" />
    </div>
  );
}

/** `/modules/data/sources/:sourceId`: one qp-data market-data source (id already validated by the route matcher). */
export function DataSourcePage({ sourceId }: { sourceId: string }) {
  const summary = useDataSummary({ autoRefreshMs: SUMMARY_REFRESH_MS });
  const [params, setParams] = useSearchParams();
  const tab = parseTab(params.get('tab'));
  // Switching tabs drops the previous tab's selection (series, day, …).
  const onTab = (value: string) => setParams(value === 'overview' ? {} : { tab: value }, { replace: true });
  const deep: DeepLink = {
    get: (key) => params.get(key),
    set: (patch) =>
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          for (const [k, v] of Object.entries(patch)) {
            if (v === null) next.delete(k);
            else next.set(k, v);
          }
          return next;
        },
        { replace: true },
      ),
  };
  return (
    <section aria-label={`行情源 ${sourceId}`} className="qp-page" data-testid="data-source-page">
      <PageMasthead
        eyebrow={
          <>
            <Link to="/modules" className="qp-section-link">
              内部模块
            </Link>
            <span className="qp-route-sep" aria-hidden="true">
              /
            </span>
            <Link to={DATA_MODULE_HREF} className="qp-section-link">
              qp-data
            </Link>
          </>
        }
        title={sourceId}
        sub={summaryLine(summary)}
        actions={<SummaryRefresh summary={summary} />}
      />

      <Tabs value={tab} onValueChange={onTab}>
        <TabsList aria-label={`行情源 ${sourceId} 分区`}>
          {TABS.map((t) => (
            <TabsTrigger key={t.value} value={t.value} data-testid={`source-tab-${t.value}`}>
              {t.label}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value="overview">
          <div className="qp-stack">
            <SourceOverview sourceId={sourceId} />
            <SummaryPanel summary={summary} testId="source-caps" title="源能力与封窗统计" icon={Gauge}>
              {(body) => <SourceCapsRows body={body} sourceId={sourceId} />}
            </SummaryPanel>
          </div>
        </TabsContent>
        <TabsContent value="history">
          <HistoryTab sourceId={sourceId} deep={deep} />
        </TabsContent>
        <TabsContent value="live">
          <LiveTab sourceId={sourceId} summary={summary} deep={deep} />
        </TabsContent>
        <TabsContent value="staging">
          <StagingTab sourceId={sourceId} deep={deep} />
        </TabsContent>
        <TabsContent value="ops">
          <SourceMaintTab sourceId={sourceId} summary={summary} />
        </TabsContent>
      </Tabs>
    </section>
  );
}
