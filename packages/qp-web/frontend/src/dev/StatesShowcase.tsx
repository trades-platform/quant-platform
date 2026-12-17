// Dev-only (import.meta.env.DEV) gallery of the view-container states for S-STATES screenshots.
// Rows are labelled fixtures; the route is compiled out of production builds.

import type { ColumnDef } from '@tanstack/react-table';
import { useState } from 'react';

import { ribbonItems } from '@/app/ConnectionRibbon';
import { CapabilityNotice } from '@/components/domain/CapabilityNotice';
import { DataTable } from '@/components/domain/DataTable';
import { Num } from '@/components/domain/Num';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { ReceiptDock } from '@/components/domain/ReceiptDock';
import { ViewFrame, type FrameState } from '@/components/domain/ViewFrame';
import { UiIcon } from '@/components/ui/UiIcon';
import { ReceiptFeed } from '@/hooks/useReceipts';
import { decSortingFn } from '@/lib/num';
import { ReceiptLedger, type StorageLike } from '@/lib/writes';
import type { ExecLinkState, MetaDoc } from '@/types/wire';

interface GateRow {
  readonly account_id: string;
  readonly unknown_cnt: string;
  readonly cash_e4: string;
}

const ROWS: readonly GateRow[] = [
  { account_id: 'acc1', unknown_cnt: '0', cash_e4: '1250000000' },
  { account_id: 'acc2', unknown_cnt: '1', cash_e4: '98000000' },
];

const COLUMNS: ColumnDef<GateRow, string>[] = [
  { accessorKey: 'account_id', header: '账户', cell: (c) => <code>{c.getValue()}</code> },
  {
    accessorKey: 'unknown_cnt',
    header: '未知委托',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.getValue()} />,
  },
  {
    accessorKey: 'cash_e4',
    header: '现金（元）',
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num kind="e4" value={c.getValue()} />,
  },
];

const SAMPLE_US = '1765951234567000';

interface Case {
  readonly id: string;
  readonly label: string;
  readonly state: FrameState;
  readonly hasData: boolean;
  readonly empty?: boolean;
  readonly hold?: boolean;
  readonly execState?: ExecLinkState;
}

const CASES: readonly Case[] = [
  { id: 'loading', label: 'loading', state: 'loading', hasData: false },
  { id: 'empty', label: 'empty', state: 'empty', hasData: true, empty: true },
  { id: 'error', label: 'error', state: 'error', hasData: false },
  { id: 'stale', label: 'stale', state: 'stale', hasData: true },
  { id: 'hold', label: 'hold', state: 'ready', hasData: true, hold: true },
  { id: 'hold-stale', label: 'hold + stale', state: 'stale', hasData: true, hold: true },
  { id: 'subs-clipped', label: 'subs-clipped', state: 'subs-clipped', hasData: true },
  { id: 'offline', label: 'offline（not_running）', state: 'offline', hasData: true, execState: 'not_running' },
  { id: 'disconnected', label: 'disconnected', state: 'disconnected', hasData: true },
  { id: 'capacity', label: 'capacity', state: 'capacity', hasData: true },
  { id: 'capability', label: 'capability', state: 'capability', hasData: false },
];

function memoryStorage(seed: Record<string, string>): StorageLike {
  const m = new Map(Object.entries(seed));
  return {
    getItem: (k) => m.get(k) ?? null,
    setItem: (k, v) => {
      m.set(k, v);
    },
    removeItem: (k) => {
      m.delete(k);
    },
  };
}

function fixtureFeed(): ReceiptFeed {
  const ledger = new ReceiptLedger(memoryStorage({}));
  const base = { web_instance: 'a'.repeat(32), build_id: 'b'.repeat(64), boot_seq: '105' };
  ledger.add({ ...base, request_key: 'web.fixture-unknown', action: 'freeze', scope_key: 'ACCOUNT:acc2', state: 'UNKNOWN', code: 'E_DELIVERY_UNKNOWN' });
  ledger.add({ ...base, request_key: 'web.fixture-executed', action: 'pause', scope_key: 'ACCOUNT:acc1', state: 'EXECUTED' });
  return new ReceiptFeed(ledger);
}

function fixtureMeta(state: ExecLinkState, allowed: boolean): MetaDoc {
  return {
    web: {
      web_instance: 'a'.repeat(32),
      build_id: 'b'.repeat(64),
      started_us: SAMPLE_US,
      server_us: SAMPLE_US,
      sse_clients: '4',
      sse_clients_max: '4',
      cache_entries: '0',
      exec_reconnects: '0',
    },
    expected: { env: 'sim', execution_group: 'cn_a', db_id: null },
    exec: {
      state,
      cache_epoch: '1',
      exec_fresh_us: null,
      observed_boot_seq: '105',
      start: { allowed, reason: allowed ? null : 'RUNNING' },
      connected: null,
      last_known: null,
    },
    launch: null,
  } as unknown as MetaDoc;
}

const RIBBON_SAMPLES = [
  ...ribbonItems({ transport: 'dead', writesLocked: false, meta: null }),
  ...ribbonItems({ transport: 'capacity', writesLocked: true, meta: null }),
  ...ribbonItems({ transport: 'stream', writesLocked: false, meta: fixtureMeta('not_running', true) }),
  ...ribbonItems({ transport: 'stream', writesLocked: false, meta: fixtureMeta('lost', false) }),
  ...ribbonItems({ transport: 'stream', writesLocked: false, meta: fixtureMeta('stopped_clean', false) }),
];

export function StatesShowcase() {
  const [feed] = useState(fixtureFeed);
  return (
    <section aria-label="视图状态（开发）" data-dev-page="states">
      <PageMasthead
        eyebrow="开发 · 仅 DEV 构建"
        title="视图十一态"
        sub="每个视图容器输出 data-view-key 与 data-state；样例行仅用于开发检查。"
      />

      <div className="qp-dev-states">
        {CASES.map((c) => (
          <div key={c.id} className="qp-dev-state" data-case={c.id}>
            <p className="qp-dev-caption">
              <code>{c.label}</code>
            </p>
            <ViewFrame
              viewKey={`account_gates#${c.id}`}
              state={c.state}
              hasData={c.hasData}
              empty={c.empty ?? false}
              title="账户与交易门"
              sampleUs={SAMPLE_US}
              staleReason={c.state === 'stale' ? 'LAGGING' : null}
              errorCode={c.state === 'error' ? 'E_VIEW_PENDING' : null}
              execState={c.execState ?? null}
              onRetry={() => undefined}
              emptyText="当前筛选下没有账户"
              {...(c.empty ? { onClearFilter: () => undefined } : {})}
              hold={c.hold ? { holds: 2, pauses: 1 } : null}
              capability={
                c.state === 'capability'
                  ? {
                      name: 'resume_preview',
                      detail: (
                        <CapabilityNotice
                          capability="resume_preview"
                          action="解除 MANUAL 暂停"
                          cli='qp admin resume --pause-id p-17 --pause-ver 3 --kind MANUAL --scope ACCOUNT --target acc1 --reason "<reason>"'
                        />
                      ),
                    }
                  : null
              }
            >
              <DataTable
                data={c.empty ? [] : ROWS}
                columns={COLUMNS}
                getRowId={(r) => r.account_id}
                label={`账户（${c.label}）`}
                stale={c.state !== 'ready' && c.state !== 'empty'}
              />
            </ViewFrame>
          </div>
        ))}
      </div>

      <section className="qp-dev-section">
        <h2 className="qp-section-title">ConnectionRibbon</h2>
        <div className="qp-ribbon-area">
          {RIBBON_SAMPLES.map((r, i) => (
            <div key={`${r.kind}-${i}`} className="qp-ribbon" data-tone={r.tone} data-kind={r.kind}>
              <UiIcon icon={r.icon} size={14} />
              <span className="qp-ribbon-text">{r.text}</span>
            </div>
          ))}
        </div>
      </section>

      <section className="qp-dev-section">
        <h2 className="qp-section-title">ReceiptDock（unknown-receipt）</h2>
        <div className="qp-dev-dock-host">
          <ReceiptDock feed={feed} inline />
        </div>
      </section>
    </section>
  );
}
