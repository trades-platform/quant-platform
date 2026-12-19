import type { ReactNode } from 'react';

export interface KvRow {
  readonly k: string;
  readonly v: ReactNode;
}

/** Compact definition grid (label → value) used inside detail sections. */
export function Kv({ rows, label }: { rows: readonly KvRow[]; label: string }) {
  return (
    <dl
      className="m-0 grid grid-cols-[repeat(auto-fill,minmax(220px,1fr))] gap-x-6 gap-y-1"
      aria-label={label}
    >
      {rows.map((r) => (
        <div key={r.k} className="flex min-h-8 items-baseline justify-between gap-3 border-t border-[var(--line)] py-1">
          <dt className="text-xs text-[var(--fg-2)]">{r.k}</dt>
          <dd className="m-0 min-w-0 truncate text-right font-mono text-[13px]" data-k={r.k}>
            {r.v ?? '—'}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** Section shell: hairline head (optional number) + optional actions; `data-section` is the stable test hook. */
export function DetailSection({
  num,
  id,
  title,
  icon,
  actions,
  children,
}: {
  num?: string;
  id: string;
  title: string;
  icon: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
}) {
  const headId = `sd-${id}-title`;
  return (
    <section className="qp-panel-quiet flex flex-col gap-3 pb-4" data-section={id} aria-labelledby={headId}>
      <div className="qp-section-head">
        <h2 className="qp-section-title" id={headId}>
          {num ? <span className="qp-section-num">{num}</span> : null}
          {icon}
          <span>{title}</span>
        </h2>
        {actions}
      </div>
      {children}
    </section>
  );
}
