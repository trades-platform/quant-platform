import { CalendarClock, Clock3, DatabaseZap, Gauge, RadioTower, SearchCode, ServerCog, Wrench } from 'lucide-react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { ProcBadge } from '@/components/domain/ObsBadge';
import { DataRestartAction } from '@/components/domain/OpsWrites';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Skeleton } from '@/components/ui/Skeleton';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { useWebSettingsLoad } from '@/hooks/useWebSettings';
import type { RuntimeInfoData } from '@/types/wire';

import { DataBarExplorer } from './DataBarExplorer';
import { DataMaintLog } from './DataMaintLog';
import { CHILD_COLUMNS, ModuleCard } from './ModulesPage';
import { SOURCE_COLUMNS, SubscribersSection } from './sourceColumns';
import {
  CacheOverview,
  ScheduleRows,
  SourceCapsTable,
  sourcesTruncatedBadge,
  SummaryClockRows,
  summaryLine,
  SummaryPanel,
  SummaryRefresh,
} from './summaryPanels';
import { SUMMARY_REFRESH_MS, useDataSummary } from './useDataSummary';

const sha12 = (sha: string) => `${sha.slice(0, 12)}…`;

/**
 * `/modules/data`: what qp-exec reports about qp-data (instance, child process, sources, subscribers) next to the
 * qp-data inspection summary (read anchor and sequence numbers, source capabilities, cache overview, schedule), the
 * read-through bar explorer, the restart action and the maintenance log.
 */
export function DataModulePage() {
  const slot = useView<RuntimeInfoData>('runtime_info');
  const d = slot.data;
  const frame = useViewFrame(slot);
  const stale = frameIsStale(frame.state);
  const webSettings = useWebSettingsLoad();
  const dataChildren = d?.children.filter((c) => c.kind === 'data') ?? [];
  const summary = useDataSummary({ autoRefreshMs: SUMMARY_REFRESH_MS });
  return (
    <section aria-label="qp-data 内部" className="qp-page" data-testid="data-module-page">
      <PageMasthead
        eyebrow={
          <Link to="/modules" className="qp-section-link">
            内部模块
          </Link>
        }
        title="qp-data 内部"
        sub={summaryLine(summary)}
        actions={<SummaryRefresh summary={summary} />}
      />

      <div className="qp-stack">
        <ViewFrame
          {...frame}
          className="qp-panel-quiet"
          testId="data-instance"
          title={
            <>
              <UiIcon icon={ServerCog} size={16} />
              <span>进程与实例</span>
              {d?.truncated ? <StatusPill kind="STALE" text="runtime_info 已截断：子进程不是全集" /> : null}
            </>
          }
        >
          {d ? (
            <>
              <div className="qp-module-grid">
                <ModuleCard
                  title="qp-data"
                  icon={RadioTower}
                  obs={d.data.obs}
                  rows={[
                    ['进程', <ProcBadge state={d.data.proc_state} />],
                    ['run_id', d.data.run_id ? <code>{d.data.run_id}</code> : null],
                    ['DataFeed', d.data.feed_addr ? <code>{d.data.feed_addr}</code> : null],
                    ['feed_instance', d.data.feed_instance ? <code>{d.data.feed_instance}</code> : null],
                    [
                      'config_sha256',
                      d.data.config_sha256 ? <code title={d.data.config_sha256}>{sha12(d.data.config_sha256)}</code> : null,
                    ],
                    ['行情源', <Num value={`${d.data.sources.length}`} />],
                  ]}
                />
              </div>
              <DataTable
                data={dataChildren}
                columns={CHILD_COLUMNS}
                getRowId={(c) => `${c.kind}:${c.name}`}
                label="qp-data 子进程"
                stale={stale}
                emptyText="qp-exec 未报告 qp-data 子进程"
              />
            </>
          ) : null}
        </ViewFrame>

        <SummaryPanel summary={summary} testId="data-clock" title="读锚与序号" icon={Clock3}>
          {(body) => <SummaryClockRows body={body} />}
        </SummaryPanel>

        <SubSection testId="data-sources" icon={RadioTower} title="行情源" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable data={d?.data.sources ?? []} columns={SOURCE_COLUMNS} getRowId={(s) => s.source_id} label="行情源" stale={stale} emptyText="qp-data 未报告任何行情源" />
        </SubSection>

        <SummaryPanel summary={summary} testId="data-source-caps" title="行情源能力与封窗统计" icon={Gauge} badge={sourcesTruncatedBadge}>
          {(body) => <SourceCapsTable body={body} />}
        </SummaryPanel>

        <SubscribersSection />

        <SubSection testId="data-read-through" icon={SearchCode} title="读穿查询（K 线探查）" stale={false}>
          <p className="qp-module-quiet">只查当前绑定的 SIGNAL 源；缓存缺块时可能触发上游拉取，并计入近期读取集。</p>
          {/* Mounted once its defaults are known: a later remount would drop a query the operator already started. */}
          {webSettings.loaded ? <DataBarExplorer defaults={webSettings.doc?.settings ?? null} /> : <Skeleton rows={2} label="读取查询默认值" />}
        </SubSection>

        <section className="qp-panel-quiet" aria-label="操作" data-testid="data-ops">
          <div className="qp-section-head">
            <h2 className="qp-section-title">
              <UiIcon icon={Wrench} size={16} />
              <span>操作</span>
            </h2>
          </div>
          <div className="qp-module-actions">
            <DataRestartAction testId="write-data-restart-data-page" />
          </div>
        </section>

        <SummaryPanel summary={summary} testId="cache-overview" title="缓存总览" icon={DatabaseZap}>
          {(body) => <CacheOverview body={body} />}
        </SummaryPanel>
        <SummaryPanel summary={summary} testId="schedule" title="定时任务" icon={CalendarClock}>
          {(body) => <ScheduleRows body={body} />}
        </SummaryPanel>
        <DataMaintLog summary={summary} testId="maint-log" />
      </div>
    </section>
  );
}
