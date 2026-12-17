/** Echo of a write scope_key: kind word + exact target, e.g. ACCOUNT · acc1, BOOK · s1:main. */
export function ScopeBadge({ scopeKey }: { scopeKey: string }) {
  const i = scopeKey.indexOf(':');
  const kind = i < 0 ? scopeKey : scopeKey.slice(0, i);
  const target = i < 0 ? null : scopeKey.slice(i + 1);
  return (
    <span className="qp-scope" data-scope-kind={kind} title={scopeKey}>
      <span className="qp-scope-kind">{kind}</span>
      {target !== null ? <code className="qp-scope-target">{target}</code> : null}
    </span>
  );
}
