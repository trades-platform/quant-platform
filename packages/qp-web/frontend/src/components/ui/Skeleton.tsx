/** Fixed row-height placeholder lines: occupies the final layout so the first snapshot causes no shift. */
export function Skeleton({ rows = 3, label }: { rows?: number; label?: string }) {
  const lines = Array.from({ length: rows }, (_, i) => i);
  return (
    <div className="qp-skeleton" aria-hidden={label ? undefined : true} aria-label={label}>
      {lines.map((i) => (
        <span key={i} className="qp-skeleton-line" data-idx={i % 3} />
      ))}
    </div>
  );
}
