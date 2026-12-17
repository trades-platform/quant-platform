import { Ban, Hammer, RefreshCw, Server } from 'lucide-react';
import { useCallback, useEffect, useId, useMemo, useState } from 'react';

import { EnvBuildTimeline } from '@/components/domain/EnvBuildTimeline';
import { LogViewer } from '@/components/domain/LogViewer';
import { Button } from '@/components/ui/Button';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine } from '@/hooks/useRealtime';
import { editWizardArtifact, type WizardDraft } from '@/lib/domain';
import type { DeployJobView } from '@/types/wire';

import { pickedWheel, ToolError, type WheelsState } from './PackageStep';
import type { WizardState } from './useWizard';
import {
  cancelBuildEnv,
  fetchEnvs,
  fetchJob,
  fetchJobs,
  jobEnvId,
  SHA256_RE,
  startBuildEnv,
  TERMINAL_JOB_STATES,
  type EnvOption,
} from './wizardApi';

export const JOB_POLL_MS = 1_500;

type EnvsState =
  | { readonly kind: 'loading' }
  | { readonly kind: 'ready'; readonly envs: readonly EnvOption[] }
  | { readonly kind: 'error'; readonly code: string; readonly detail: string | null };

function useBuildJob(jobId: string | null) {
  const engine = useEngine();
  const [job, setJob] = useState<DeployJobView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => engine.subscribeJobs(() => setTick((t) => t + 1)), [engine]);

  useEffect(() => {
    if (jobId === null) return undefined;
    const ctl = new AbortController();
    void fetchJob(jobId, ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      if (r.ok) {
        setJob(r.value);
        setError(null);
      } else {
        setError(`${r.code}${r.detail ? ` · ${r.detail}` : ''}`);
      }
    });
    return () => ctl.abort();
  }, [jobId, tick]);

  const terminal = job !== null && job.job_id === jobId && TERMINAL_JOB_STATES.has(job.state);
  useEffect(() => {
    if (jobId === null || terminal) return undefined;
    const t = setInterval(() => setTick((x) => x + 1), JOB_POLL_MS);
    return () => clearInterval(t);
  }, [jobId, terminal]);

  return { job: job !== null && job.job_id === jobId ? job : null, error };
}

export function EnvStep({ w, draft, frozen, wheels }: { w: WizardState; draft: WizardDraft; frozen: boolean; wheels: WheelsState }) {
  const selId = useId();
  const update = w.update;
  const wheelName = draft.wheel || pickedWheel(draft, wheels)?.wheel || '';
  const [envs, setEnvs] = useState<EnvsState>({ kind: 'loading' });
  const [envTick, setEnvTick] = useState(0);
  const [choice, setChoice] = useState('');
  const [buildErr, setBuildErr] = useState<{ code: string; detail: string | null } | null>(null);
  const [starting, setStarting] = useState(false);
  const [cancelNote, setCancelNote] = useState<string | null>(null);

  useEffect(() => {
    const ctl = new AbortController();
    void fetchEnvs(ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      setEnvs(r.ok ? { kind: 'ready', envs: r.value } : { kind: 'error', code: r.code, detail: r.detail });
    });
    return () => ctl.abort();
  }, [envTick]);

  // Re-attach to an in-flight build for this wheel (page reload / come back to step ②).
  useEffect(() => {
    if (frozen || draft.buildJobId !== null || wheelName === '' || SHA256_RE.test(draft.envId)) return undefined;
    const ctl = new AbortController();
    void fetchJobs(ctl.signal).then((r) => {
      if (ctl.signal.aborted || !r.ok) return;
      const running = r.value
        .filter((j) => (j.kind ?? 'build-env') === 'build-env' && !TERMINAL_JOB_STATES.has(j.state) && j.request?.wheel === wheelName)
        .sort((a, b) => (a.job_id < b.job_id ? 1 : -1))[0];
      if (running) update((d) => (d.buildJobId === null ? editWizardArtifact(d, { buildJobId: running.job_id }) : d));
    });
    return () => ctl.abort();
  }, [frozen, draft.buildJobId, draft.envId, wheelName, update]);

  const { job, error: jobError } = useBuildJob(draft.buildJobId);
  const builtEnv = job ? jobEnvId(job) : null;

  // A successful build for this draft selects its environment.
  useEffect(() => {
    const forOtherWheel = job?.request?.wheel !== undefined && job.request.wheel !== wheelName;
    if (frozen || builtEnv === null || forOtherWheel) return;
    update((d) => (d.envId === builtEnv ? d : editWizardArtifact(d, { envId: builtEnv })));
  }, [frozen, builtEnv, job, wheelName, update]);

  // Environments known to pair with this wheel (from registered generations).
  const paired = useMemo(() => {
    const m = new Map<string, string[]>();
    for (const item of w.catalog.data?.items ?? []) {
      for (const g of item.recent_generations ?? []) {
        if (g.wheel_sha256 === draft.wheelSha256) m.set(g.env_id, [...(m.get(g.env_id) ?? []), `${item.strategy_id}#${g.generation}`]);
      }
    }
    if (w.base && w.base.wheel_sha256 === draft.wheelSha256) {
      m.set(w.base.env_id, [...(m.get(w.base.env_id) ?? []), `基准 #${w.base.generation}`]);
    }
    return m;
  }, [w.catalog.data, w.base, draft.wheelSha256]);

  const options = useMemo(() => {
    const ids = new Set<string>(envs.kind === 'ready' ? envs.envs.map((e) => e.envId) : []);
    for (const id of paired.keys()) ids.add(id);
    return [...ids].sort((a, b) => (paired.has(a) === paired.has(b) ? (a < b ? -1 : 1) : paired.has(a) ? -1 : 1));
  }, [envs, paired]);

  const build = useCallback(async () => {
    if (wheelName === '') return;
    setStarting(true);
    setBuildErr(null);
    const r = await startBuildEnv(wheelName);
    setStarting(false);
    if (r.ok) update((d) => editWizardArtifact(d, { buildJobId: r.value.job_id, envId: '' }));
    else setBuildErr({ code: r.code, detail: r.detail });
  }, [wheelName, update]);

  const cancel = useCallback(async () => {
    if (draft.buildJobId === null) return;
    const r = await cancelBuildEnv(draft.buildJobId);
    setCancelNote(r.ok ? '已写入取消标记：构建进程会在阶段边界退出，以任务状态为准' : `取消失败 · ${r.code}`);
  }, [draft.buildJobId]);

  const running = job !== null && !TERMINAL_JOB_STATES.has(job.state);
  const pick = choice || (SHA256_RE.test(draft.envId) ? draft.envId : '');

  return (
    <div className="flex flex-col gap-5">
      <section className="flex flex-col gap-2" aria-label="当前环境">
        <p className="m-0 text-[13px]">
          当前环境 env_id{' '}
          <code className="break-all font-mono font-semibold" data-testid="current-env">
            {draft.envId || '未选定'}
          </code>
        </p>
      </section>

      <section className="flex flex-col gap-2" aria-label="复用已封存环境">
        <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
          <UiIcon icon={Server} size={16} />
          <span>复用已封存环境</span>
        </h3>
        <div className="flex flex-wrap items-end gap-3">
          <div className="qp-field">
            <label htmlFor={selId} className="qp-label">
              env_id
            </label>
            <NativeSelect id={selId} value={pick} disabled={frozen || options.length === 0} data-testid="select-env" onChange={(e) => setChoice(e.currentTarget.value)}>
              <option value="">— 选择环境 —</option>
              {options.map((id) => (
                <option key={id} value={id}>
                  {id.slice(0, 16)}…{paired.has(id) ? ` · 已知与此 wheel 配对（${(paired.get(id) ?? []).join('、')}）` : ' · 未知 wheel'}
                </option>
              ))}
            </NativeSelect>
          </div>
          <Button
            size="sm"
            disabled={frozen || pick === '' || pick === draft.envId}
            data-testid="btn-use-env"
            onClick={() => {
              // A manual choice detaches the build job so a later job refresh never overrides it.
              setChoice('');
              update((d) => editWizardArtifact(d, { envId: pick, buildJobId: null }));
            }}
          >
            使用此环境
          </Button>
          <Button size="sm" onClick={() => setEnvTick((t) => t + 1)}>
            <UiIcon icon={RefreshCw} size={14} />
            <span>刷新</span>
          </Button>
        </div>
        {pick !== '' && !paired.has(pick) ? (
          <p className="m-0 text-xs text-[var(--fg-3)]">环境列表不记录 wheel：复用前请确认该环境确由此 wheel 构建；同一 wheel 重新构建会直接复用已有环境。</p>
        ) : null}
        {envs.kind === 'error' ? <ToolError what="列出已封存环境" code={envs.code} detail={envs.detail} /> : null}
      </section>

      <section className="flex flex-col gap-3" aria-label="构建新环境">
        <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold">
          <UiIcon icon={Hammer} size={16} />
          <span>构建新环境（build-env：RESOLVE → CREATE → INSTALL → SEAL_RUNTIME → DESCRIBE → PUBLISH）</span>
        </h3>
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" variant="primary" disabled={frozen || wheelName === '' || running || starting} data-testid="btn-build-env" onClick={() => void build()}>
            <UiIcon icon={Hammer} size={14} />
            <span>{job && !running ? '重新构建' : '构建环境'}</span>
          </Button>
          {running ? (
            <Button size="sm" variant="danger-outline" disabled={job?.cancel_requested === true} data-testid="btn-cancel-build" onClick={() => void cancel()}>
              <UiIcon icon={Ban} size={14} />
              <span>请求取消</span>
            </Button>
          ) : null}
          {wheelName === '' ? <span className="text-xs text-[var(--fg-3)]">需先在 ① 选定 wheel 文件</span> : null}
        </div>
        {buildErr ? <ToolError what="启动构建" code={buildErr.code} detail={buildErr.detail} /> : null}
        {cancelNote ? <p className="qp-note-line m-0">{cancelNote}</p> : null}
        {draft.buildJobId !== null && job === null ? (
          <p className="qp-note-line m-0" data-testid="build-loading">
            {jobError ? `读取构建任务 ${draft.buildJobId} 失败 · ${jobError}` : `正在读取构建任务 ${draft.buildJobId}…`}
          </p>
        ) : null}
        {job ? (
          <div className="flex flex-col gap-2" data-testid="build-job">
            <EnvBuildTimeline job={job} />
            {job.state === 'SUCCEEDED' && builtEnv ? (
              <p className="m-0 text-[13px]" role="status">
                构建完成{job.result?.reused ? '（复用已有环境）' : ''} · env_id <code className="break-all font-mono">{builtEnv}</code>
              </p>
            ) : null}
            {TERMINAL_JOB_STATES.has(job.state) && job.state !== 'SUCCEEDED' ? (
              <p className="qp-why m-0" role="alert" data-testid="build-failed">
                构建未完成（{job.state}）：没有产生环境，不能用于登记。
              </p>
            ) : null}
            <LogViewer text={job.log_tail ?? null} title={`构建任务 ${job.job_id} 日志`} truncatedNote="最多末尾 16 KiB" />
          </div>
        ) : null}
      </section>
    </div>
  );
}
