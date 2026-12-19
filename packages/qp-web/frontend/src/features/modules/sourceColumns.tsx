// qp-data tables shared by /modules and /modules/data: market-data sources (source_id drills down) and subscribers.

import type { ColumnDef } from '@tanstack/react-table';
import { RadioTower } from 'lucide-react';
import { Link } from 'react-router';

import { DataTable } from '@/components/domain/DataTable';
import { WEB_INSPECTOR_PREFIX } from '@/components/domain/DataRestartImpact';
import { Num } from '@/components/domain/Num';
import { StatusDot, StatusPill } from '@/components/domain/StatusPill';
import { frameIsStale, useViewFrame, ViewFrame } from '@/components/domain/ViewFrame';
import { Badge } from '@/components/ui/Badge';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { dataSourceHref, SOURCE_ID_RE, sourceRoleText, sourceStatusText } from '@/lib/domain';
import { decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { DataSubscribersData, RuntimeInfoData } from '@/types/wire';

export type DataSource = RuntimeInfoData['data']['sources'][number];
type Subscriber = DataSubscribersData['items'][number];

const ts = (us: string | null | undefined) => <span className="qp-ts">{fmtTsUs(us ?? null)}</span>;

/** A source id the router would reject renders as plain text instead of a link that would 404 or throw. */
export function SourceIdCell({ id }: { id: string }) {
  return SOURCE_ID_RE.test(id) ? (
    <Link to={dataSourceHref(id)} className="qp-rail-link" data-testid={`link-source-${id}`}>
      {id}
    </Link>
  ) : (
    <code>{id}</code>
  );
}

export function SourceRole({ source: s }: { source: DataSource }) {
  const bad = s.status !== 'OK';
  return (
    <span className="qp-role" data-role={s.role}>
      {sourceRoleText(s.role)}
      {bad ? (s.role === 'SIGNAL' ? ' · 不影响账户' : ' · 阻塞下单定价') : ''}
    </span>
  );
}

export function SourceStatus({ source: s }: { source: DataSource }) {
  if (s.status === 'OK') return <StatusDot tone="ok" text={sourceStatusText('OK')} />;
  return <StatusPill kind={s.role === 'REFERENCE' ? 'DANGER' : 'WARN'} text={sourceStatusText(s.status)} />;
}

export const SOURCE_COLUMNS: ColumnDef<DataSource, unknown>[] = [
  { accessorKey: 'source_id', header: '源', cell: (c) => <SourceIdCell id={c.row.original.source_id} /> },
  { accessorKey: 'role', header: '角色', cell: (c) => <SourceRole source={c.row.original} /> },
  { accessorKey: 'status', header: '状态', cell: (c) => <SourceStatus source={c.row.original} /> },
  { accessorKey: 'src_gen', header: '源代次', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.src_gen} /> },
  { accessorKey: 'lag_ms', header: '延迟 ms', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.lag_ms} /> },
  { accessorKey: 'reconnects', header: '重连', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.reconnects} /> },
  {
    accessorKey: 'subscribed_symbols',
    header: '订阅标的',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.subscribed_symbols} />,
  },
  { id: 'recv', header: '最近接收', enableSorting: false, cell: (c) => ts(c.row.original.last_recv_us) },
  { accessorKey: 'last_error', header: '最近错误', cell: (c) => c.row.original.last_error ?? '—' },
];

/** qp-web's own read-only inspector connections (`qp-web-…`) are shown as they are, tagged, never hidden. */
function SubscriberId({ id }: { id: string }) {
  return (
    <span className="inline-flex items-center gap-2">
      <code>{id}</code>
      {id.startsWith(WEB_INSPECTOR_PREFIX) ? (
        <Badge title="qp-web 的只读检视短连接：仅在一次查询期间出现" tone="neutral">
          Web 检视
        </Badge>
      ) : null}
    </span>
  );
}

const SUBSCRIBER_COLUMNS: ColumnDef<Subscriber, unknown>[] = [
  { accessorKey: 'strategy_id', header: '策略 / 客户端', cell: (c) => <SubscriberId id={c.row.original.strategy_id} /> },
  { accessorKey: 'queue_depth', header: '队列', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.queue_depth} /> },
  { accessorKey: 'dropped_cnt', header: '丢弃', sortingFn: decSortingFn, meta: { numeric: true }, cell: (c) => <Num value={c.row.original.dropped_cnt} /> },
  { id: 'delivered', header: '最近送达', enableSorting: false, cell: (c) => ts(c.row.original.last_delivered_us) },
];

export function SubscribersSection() {
  const slot = useView<DataSubscribersData>('data_subscribers');
  const items = slot.data?.items ?? [];
  const frame = useViewFrame(slot, { isEmpty: items.length === 0 });
  return (
    <ViewFrame
      {...frame}
      className="qp-panel-quiet"
      testId="subscribers"
      title={
        <>
          <UiIcon icon={RadioTower} size={16} />
          <span>qp-data 订阅者</span>
          <span className="qp-section-count">{items.length}</span>
          {slot.data?.next_cursor ? <StatusPill kind="STALE" text="仅首页（更多订阅者未展开）" /> : null}
        </>
      }
      emptyText="当前没有策略订阅 qp-data"
    >
      <DataTable data={items} columns={SUBSCRIBER_COLUMNS} getRowId={(r) => r.strategy_id} label="qp-data 订阅者" stale={frameIsStale(frame.state)} />
    </ViewFrame>
  );
}
