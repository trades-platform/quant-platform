import type { ColumnDef } from '@tanstack/react-table';
import { GitCompare } from 'lucide-react';
import { createContext, useContext, useId, useMemo, useState } from 'react';

import { DataTable } from '@/components/domain/DataTable';
import { JsonDiff } from '@/components/domain/JsonDiff';
import { Num } from '@/components/domain/Num';
import { StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import { useView } from '@/hooks/useRealtime';
import { viewKey } from '@/lib/api';
import { cmpDec, decSortingFn } from '@/lib/num';
import { fmtTsUs } from '@/lib/time';
import type { ConfigBlobData, GenerationSummaryRow } from '@/types/wire';

import { DetailSection, Kv } from './Kv';
import type { StrategyActions } from './useStrategyActions';
import type { StrategyDetailData } from './useStrategyDetail';

const SwitchCtx = createContext<StrategyActions | null>(null);

function SwitchCell({ gen }: { gen: GenerationSummaryRow }) {
  const actions = useContext(SwitchCtx);
  if (!actions || gen.state !== 'REGISTERED') return <span className="text-xs text-[var(--fg-3)]">—</span>;
  const g = actions.gate('switch', gen);
  return (
    <span className="inline-flex flex-col items-end gap-1">
      <Button
        size="sm"
        variant="danger-outline"
        disabled={!g.enabled}
        title={g.reason ?? undefined}
        data-testid={`btn-switch-${gen.generation}`}
        onClick={() => actions.open('switch', gen)}
      >
        <UiIcon icon={GitCompare} size={14} />
        <span>激活此代次…</span>
      </Button>
      {g.enabled ? null : (
        <span className="qp-why m-0 text-xs" data-testid={`why-switch-${gen.generation}`}>
          {g.reason}
        </span>
      )}
    </span>
  );
}

const short = (h: string) => `${h.slice(0, 10)}…`;

const GEN_COLUMNS: ColumnDef<GenerationSummaryRow, unknown>[] = [
  {
    id: 'generation',
    header: '代次',
    accessorFn: (g) => g.generation,
    sortingFn: decSortingFn,
    meta: { numeric: true },
    cell: (c) => <Num value={c.row.original.generation} />,
  },
  {
    id: 'state',
    header: '状态',
    enableSorting: false,
    cell: (c) => {
      const s = c.row.original.state;
      return <StatusPill kind={s === 'ACTIVE' ? 'OK' : s === 'RETIRED' ? 'DISABLED' : 'UNOBSERVED'} text={s} />;
    },
  },
  { id: 'entry', header: '入口点', enableSorting: false, cell: (c) => <code className="font-mono text-xs">{c.row.original.entry_point}</code> },
  { id: 'env', header: 'env_id', enableSorting: false, cell: (c) => <code className="font-mono text-xs">{short(c.row.original.env_id)}</code> },
  {
    id: 'params',
    header: 'params / book',
    enableSorting: false,
    cell: (c) => (
      <code className="font-mono text-xs">
        {short(c.row.original.params_hash)} / {short(c.row.original.book_cfg_hash)}
      </code>
    ),
  },
  { id: 'reg', header: '登记', enableSorting: false, cell: (c) => <span className="font-mono text-xs">{fmtTsUs(c.row.original.registered_us)}</span> },
  { id: 'act', header: '操作', enableSorting: false, meta: { numeric: true }, cell: (c) => <SwitchCell gen={c.row.original} /> },
];

const genId = (g: GenerationSummaryRow) => g.generation;

function useBlob(kind: 'PARAMS' | 'BOOK_CONFIG', sha: string | null) {
  const slot = useView<ConfigBlobData>(sha === null ? null : viewKey('config_blob', { kind, sha256: sha }));
  if (sha === null) return { body: null, error: null };
  if (slot.status === 'error') return { body: null, error: slot.errorCode ?? 'ERROR' };
  return { body: slot.data?.body ?? null, error: null };
}

function BlobDiff({
  kind,
  a,
  b,
}: {
  kind: 'PARAMS' | 'BOOK_CONFIG';
  a: GenerationSummaryRow | null;
  b: GenerationSummaryRow | null;
}) {
  const hash = (g: GenerationSummaryRow | null) => (g === null ? null : kind === 'PARAMS' ? g.params_hash : g.book_cfg_hash);
  const left = useBlob(kind, hash(a));
  const right = useBlob(kind, hash(b));
  const err = left.error ?? right.error;
  return (
    <JsonDiff
      title={kind === 'PARAMS' ? '参数（params_text）差异' : 'book_config 差异'}
      leftLabel={a ? `#${a.generation}` : 'A'}
      rightLabel={b ? `#${b.generation}` : 'B'}
      left={left.body}
      right={right.body}
      pendingText={err ? `读取配置原文失败 · ${err}` : a && b ? '正在读取两代配置原文（config_blob）…' : '请选择两个代次'}
      testId={`diff-${kind.toLowerCase()}`}
    />
  );
}

/** Default comparison: active generation (A) against the newest other generation (B). */
export function defaultPair(gens: readonly GenerationSummaryRow[], active: string | null): [string | null, string | null] {
  const sorted = [...gens].sort((x, y) => cmpDec(y.generation, x.generation));
  const a = active ?? sorted[1]?.generation ?? null;
  const b = sorted.find((g) => g.generation !== a)?.generation ?? null;
  return [a, b];
}

export function GenerationsSection({ d, actions }: { d: StrategyDetailData; actions: StrategyActions }) {
  const active = d.cat?.active_generation ?? null;
  const [defA, defB] = useMemo(() => defaultPair(d.gens, active), [d.gens, active]);
  const [selA, setA] = useState<string | null>(null);
  const [selB, setB] = useState<string | null>(null);
  const aId = useId();
  const bId = useId();
  const pickA = selA ?? defA;
  const pickB = selB ?? defB;
  const byGen = (v: string | null) => d.gens.find((g) => g.generation === v) ?? null;
  const ga = byGen(pickA);
  const gb = byGen(pickB);
  const activeRow = byGen(active);

  return (
    <DetailSection num="02" id="generations" title="激活代次与代次差异" icon={<UiIcon icon={GitCompare} size={16} />}>
      <Kv
        label="激活代次"
        rows={[
          { k: '激活代次', v: active === null ? '无' : <Num value={active} /> },
          { k: '入口点', v: activeRow?.entry_point ?? '—' },
          { k: 'spec_hash', v: activeRow ? short(activeRow.spec_hash) : '—' },
          { k: '启用时间', v: fmtTsUs(activeRow?.promoted_us) },
        ]}
      />
      <SwitchCtx.Provider value={actions}>
        <DataTable
          data={d.gens}
          columns={GEN_COLUMNS}
          getRowId={genId}
          label="代次列表"
          stale={d.generations.stale && d.generations.meta !== null}
          initialSorting={[{ id: 'generation', desc: true }]}
          emptyText="没有已登记代次。"
        />
      </SwitchCtx.Provider>
      {d.generations.data?.next_before ? (
        <p className="m-0 text-xs text-[var(--fg-3)]">仅显示最近 50 个代次；更早代次请用主机 CLI 查询。</p>
      ) : null}

      {d.gens.length >= 2 ? (
        <div className="flex flex-col gap-3" data-testid="generation-diff">
          <div className="flex flex-wrap items-end gap-4">
            <div className="qp-field">
              <label htmlFor={aId} className="qp-label">
                A（基准）
              </label>
              <NativeSelect id={aId} value={pickA ?? ''} onChange={(e) => setA(e.currentTarget.value || null)}>
                {d.gens.map((g) => (
                  <option key={g.generation} value={g.generation}>
                    #{g.generation} {g.state}
                  </option>
                ))}
              </NativeSelect>
            </div>
            <div className="qp-field">
              <label htmlFor={bId} className="qp-label">
                B（对比）
              </label>
              <NativeSelect id={bId} value={pickB ?? ''} onChange={(e) => setB(e.currentTarget.value || null)}>
                {d.gens.map((g) => (
                  <option key={g.generation} value={g.generation}>
                    #{g.generation} {g.state}
                  </option>
                ))}
              </NativeSelect>
            </div>
          </div>
          <BlobDiff kind="PARAMS" a={ga} b={gb} />
          <BlobDiff kind="BOOK_CONFIG" a={ga} b={gb} />
        </div>
      ) : (
        <p className="qp-empty-line m-0">少于两个代次：没有可比较的代次差异。</p>
      )}
    </DetailSection>
  );
}
