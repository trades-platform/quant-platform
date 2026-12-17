import { fmtTsUs } from '@/lib/time';
import type { DeployJobView } from '@/types/wire';

import { BUILD_ENV_STAGES, PhaseSteps } from './PhaseSteps';
import { StatusDot, StatusPill } from './StatusPill';

const FAILED = new Set(['FAILED', 'ABANDONED', 'CANCELLED']);

export function JobStateBadge({ state }: { state: string }) {
  if (state === 'SUCCEEDED') return <StatusDot tone="ok" text="SUCCEEDED" />;
  if (FAILED.has(state)) return <StatusPill kind="DANGER" text={state} />;
  if (state === 'RUNNING' || state === 'PENDING') return <StatusPill kind="WARN" text={state} />;
  return <StatusPill kind="UNOBSERVED" text={state} />;
}

/** build-env job: the six tool stages with the current one marked; failures stop at the stage reached. */
export function EnvBuildTimeline({ job }: { job: DeployJobView }) {
  const failed = FAILED.has(job.state);
  return (
    <div className="qp-build" data-job-state={job.state}>
      <div className="qp-build-head">
        <code>{job.job_id}</code>
        <JobStateBadge state={job.state} />
        <span className="qp-build-meta">
          创建 {fmtTsUs(job.created_us ?? null)}
          {job.cancel_requested ? ' · 已请求取消（仅写取消标记，进程退出以任务状态为准）' : ''}
        </span>
      </div>
      {job.error ? (
        <p className="qp-field-err m-0" data-testid="build-error">
          {job.error}
        </p>
      ) : job.progress && !failed && job.state !== 'SUCCEEDED' ? (
        <p className="qp-note-line m-0">{job.progress}</p>
      ) : null}
      <PhaseSteps
        steps={BUILD_ENV_STAGES}
        current={job.stage ?? job.phase ?? null}
        failed={failed}
        complete={job.state === 'SUCCEEDED'}
        label={`构建任务 ${job.job_id} 阶段`}
      />
    </div>
  );
}
