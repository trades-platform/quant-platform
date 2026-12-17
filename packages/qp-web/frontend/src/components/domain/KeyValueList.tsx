import type { ReactNode } from 'react';

export type KvRow = readonly [label: string, value: ReactNode];

/** Label/value pairs on hairlines; values are right-aligned so Num columns line up. */
export function KeyValueList({ rows, testId }: { rows: readonly KvRow[]; testId?: string }) {
  return (
    <dl className="qp-kv" data-testid={testId}>
      {rows.map(([label, value]) => (
        <div key={label} className="qp-kv-row">
          <dt>{label}</dt>
          <dd>{value === null || value === undefined || value === '' ? <span className="qp-kv-null">—</span> : value}</dd>
        </div>
      ))}
    </dl>
  );
}
