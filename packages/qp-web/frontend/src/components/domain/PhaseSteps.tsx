/** Ordered phase chips: done / current / todo; an unknown current phase is shown on its own, never guessed. */
export function PhaseSteps({
  steps,
  current,
  failed = false,
  complete = false,
  label,
}: {
  steps: readonly string[];
  current: string | null | undefined;
  failed?: boolean;
  /** Every step finished (e.g. SUCCEEDED): all chips are `done`. */
  complete?: boolean;
  label: string;
}) {
  const idx = current ? steps.indexOf(current) : -1;
  const shown = idx < 0 && current ? [...steps, current] : steps;
  const curIdx = complete ? shown.length : idx < 0 && current ? shown.length - 1 : idx;
  return (
    <ol className="qp-steps" aria-label={label}>
      {shown.map((s, i) => (
        <li
          key={s}
          className="qp-step"
          data-step={i < curIdx ? 'done' : i === curIdx ? (failed ? 'failed' : 'current') : 'todo'}
          aria-current={i === curIdx ? 'step' : undefined}
        >
          {s}
        </li>
      ))}
    </ol>
  );
}

/** Long-operation phases exactly as qp-exec advances them (app/ops.py). */
export const LONG_OP_PHASES: Readonly<Record<string, readonly string[]>> = {
  strat_start: ['SPAWN'],
  strat_stop: ['FENCE', 'CANCEL', 'VERIFY'],
  strat_restart: ['FENCE', 'CANCEL', 'VERIFY', 'SPAWN'],
  strat_switch: ['FENCE', 'CANCEL', 'VERIFY', 'ACTIVATE', 'SPAWN'],
};

/** The six build-env stages of `qp deploy build-env` (qp_cli/deploy/builder.py). */
export const BUILD_ENV_STAGES: readonly string[] = ['RESOLVE', 'CREATE', 'INSTALL', 'SEAL_RUNTIME', 'DESCRIBE', 'PUBLISH'];

/** Shutdown lifecycle as reported by runtime_info.lifecycle.state. */
export const LIFECYCLE_STEPS: readonly string[] = ['RUNNING', 'DRAINING', 'STOPPING', 'STOPPED_CLEAN'];
