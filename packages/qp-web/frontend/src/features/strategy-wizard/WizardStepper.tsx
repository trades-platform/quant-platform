import { CircleCheck, CircleHelp, CircleX, Lock } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';
import type { WizardStepNum } from '@/lib/domain';

import { circled, type StepView } from './wizardModel';

const STATE_TEXT: Record<StepView['state'], string> = {
  done: '已完成',
  current: '当前',
  todo: '未完成',
  locked: '锁定',
  failed: '被拒绝',
  unknown: '结果未知',
};

function Mark({ state }: { state: StepView['state'] }) {
  if (state === 'done') return <UiIcon icon={CircleCheck} size={14} />;
  if (state === 'locked') return <UiIcon icon={Lock} size={14} />;
  if (state === 'failed') return <UiIcon icon={CircleX} size={14} />;
  if (state === 'unknown') return <UiIcon icon={CircleHelp} size={14} />;
  return null;
}

/** Eight-step bar: every step shows its state; a locked step is disabled and says which earlier step blocks it. */
export function WizardStepper({ steps, onPick }: { steps: readonly StepView[]; onPick: (n: WizardStepNum) => void }) {
  const firstLock = steps.find((s) => s.lockReason !== null)?.lockReason ?? null;
  return (
    <nav aria-label="向导步骤" className="flex flex-col gap-2">
      <ol className="qp-wizard-steps" data-testid="wizard-stepper">
        {steps.map((s) => (
          <li key={s.n}>
            <button
              type="button"
              className="qp-wizard-step"
              data-state={s.state}
              data-testid={`wizard-step-${s.n}`}
              disabled={s.lockReason !== null}
              aria-current={s.state === 'current' ? 'step' : undefined}
              title={s.lockReason ?? s.incomplete ?? '已完成'}
              onClick={() => onPick(s.n)}
            >
              <span className="qp-wizard-step-num">
                {circled(s.n)}
                <Mark state={s.state} />
              </span>
              <span className="qp-wizard-step-title">{s.title}</span>
              <span className="qp-wizard-step-state">{STATE_TEXT[s.state]}</span>
            </button>
          </li>
        ))}
      </ol>
      {firstLock ? (
        <p className="m-0 inline-flex items-center gap-2 text-xs text-[var(--fg-2)]" data-testid="wizard-lock-reason">
          <UiIcon icon={Lock} size={14} />
          <span>后续步骤锁定 · {firstLock}</span>
        </p>
      ) : null}
    </nav>
  );
}
