import { CalendarClock, DatabaseZap, RadioTower, SearchCode, ServerCog, Wrench } from 'lucide-react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { ProcBadge } from '@/components/domain/ObsBadge';
import { DataRestartAction } from '@/components/domain/OpsWrites';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { useWebSettings } from '@/hooks/useWebSettings';
import type { RuntimeInfoData } from '@/types/wire';

import { DataBarExplorer } from './DataBarExplorer';
import { DataMaintLog } from './DataMaintLog';
import { CHILD_COLUMNS, ModuleCard } from './ModulesPage';
import { PlannedSection } from './PlannedSection';
import { SOURCE_COLUMNS, SubscribersSection } from './sourceColumns';
import { useDataSummary } from './useDataSummary';

const sha12 = (sha: string) => `${sha.slice(0, 12)}…`;

/** Every data_maint operation; starting one happens on the bound source's page. */
function MaintLogSection() {
  // The summary only expands existing operations: nothing is read from qp-data while there are none.
  const summary = useDataSummary({ onlyWithOps: true });
  return <DataMaintLog summary={summary} testId="maint-log" />;
}

/**
 * `/modules/data`: what qp-exec already reports about qp-data (instance, child process, sources, subscribers), the
 * read-through bar explorer and the restart action. Cache inspection and maintenance are fixed placeholders.
 */
export function DataModulePage() {
  const slot = useView<RuntimeInfoData>('runtime_info');
  const d = slot.data;
  const frame = useViewFrame(slot);
  const stale = frameIsStale(frame.state);
  const webSettings = useWebSettings();
  const dataChildren = d?.children.filter((c) => c.kind === 'data') ?? [];
  return (
    <section aria-label="qp-data 内部" className="qp-page" data-testid="data-module-page">
      <PageMasthead
        eyebrow={
          <Link to="/modules" className="qp-section-link">
            内部模块
          </Link>
        }
        title="qp-data 内部"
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

        <SubSection testId="data-sources" icon={RadioTower} title="行情源" stale={stale} sampleUs={frame.sampleUs}>
          <DataTable data={d?.data.sources ?? []} columns={SOURCE_COLUMNS} getRowId={(s) => s.source_id} label="行情源" stale={stale} emptyText="qp-data 未报告任何行情源" />
        </SubSection>

        <SubscribersSection />

        <SubSection testId="data-read-through" icon={SearchCode} title="读穿查询（K 线探查）" stale={false}>
          <p className="qp-module-quiet">只查当前绑定的 SIGNAL 源；缓存缺块时可能触发上游拉取，并计入近期读取集。</p>
          <DataBarExplorer key={webSettings?.etag ?? 'defaults'} defaults={webSettings?.settings ?? null} />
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

        <PlannedSection
          id="cache-overview"
          icon={DatabaseZap}
          title="缓存总览"
          detail="HistoryStore、Live(D)、暂存区与当日前缀的容量和计数，锚日守卫与加载器状态"
        />
        <PlannedSection id="schedule" icon={CalendarClock} title="定时任务" detail="盘后暂存、盘前预热的日期与参数" />
        <MaintLogSection />
      </div>
    </section>
  );
}
