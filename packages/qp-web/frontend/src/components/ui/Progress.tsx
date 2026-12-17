import * as ProgressPrimitive from '@radix-ui/react-progress';

/** Determinate progress for real staged work only (e.g. build-env phases); `value` is a step count. */
export function Progress({ value, max, label }: { value: number; max: number; label: string }) {
  return (
    <ProgressPrimitive.Root className="qp-progress" value={value} max={max} aria-label={label}>
      <ProgressPrimitive.Indicator
        className="qp-progress-bar"
        style={{ transform: `translateX(-${100 - (max > 0 ? (value / max) * 100 : 0)}%)` }}
      />
    </ProgressPrimitive.Root>
  );
}
