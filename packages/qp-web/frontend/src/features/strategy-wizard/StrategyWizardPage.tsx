import { ArrowLeft, ArrowRight, History, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { draftFrozen, strategyHref, type WizardDraft, type WizardStepNum } from '@/lib/domain';

import { BookStep, ParamsStep, ValidateStep } from './ConfigSteps';
import { EnvStep } from './EnvStep';
import { PackageStep, type WheelsState } from './PackageStep';
import { DeployTxStep, StartTxStep, SwitchTxStep } from './TxSteps';
import { useWizard, type WizardState } from './useWizard';
import { fetchWheels } from './wizardApi';
import { circled, STEP_TITLE } from './wizardModel';
import { WizardStepper } from './WizardStepper';

export type StrategyWizardPageProps = { readonly mode: 'new' } | { readonly mode: 'deploy'; readonly strategyId: string };

function useWheels(): { wheels: WheelsState; reload: () => void } {
  const [wheels, setWheels] = useState<WheelsState>({ kind: 'loading' });
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const ctl = new AbortController();
    void fetchWheels(ctl.signal).then((r) => {
      if (ctl.signal.aborted) return;
      setWheels(r.ok ? { kind: 'ready', wheels: r.value } : { kind: 'error', code: r.code, detail: r.detail });
    });
    return () => ctl.abort();
  }, [tick]);
  const reload = useCallback(() => {
    setWheels({ kind: 'loading' });
    setTick((t) => t + 1);
  }, []);
  return { wheels, reload };
}

function RestoredBanner({ w }: { w: WizardState }) {
  const r = w.restored;
  if (r === null) return null;
  return (
    <div
      className="flex flex-wrap items-center gap-3 rounded-[3px] border border-l-[3px] border-[var(--warn)] bg-[var(--warn-bg)] px-3 py-2 text-[13px] text-[var(--fg)]"
      role="status"
      data-testid="draft-restored-banner"
    >
      <UiIcon icon={History} size={16} />
      <span className="font-semibold">草稿恢复</span>
      <span>
        已从本浏览器会话恢复未提交草稿（上次停在 {circled(r.step)} {STEP_TITLE[r.step]}）。恢复后不会自动发送任何写请求；
        {r.recheck.length > 0 ? `需重新核对：${r.recheck.join('、')}。` : '服务端答复按指纹核对。'}
      </span>
      <span className="ml-auto inline-flex gap-2">
        <Button size="sm" onClick={w.dismissRestored} data-testid="btn-keep-draft">
          继续此草稿
        </Button>
        <Button size="sm" variant="danger-outline" onClick={w.discard} data-testid="btn-discard-restored">
          <UiIcon icon={Trash2} size={14} />
          <span>放弃本地草稿</span>
        </Button>
      </span>
    </div>
  );
}

function StepBody({ w, draft, wheels, reloadWheels }: { w: WizardState; draft: WizardDraft; wheels: WheelsState; reloadWheels: () => void }) {
  const frozen = draftFrozen(draft);
  switch (draft.step) {
    case 1:
      return <PackageStep w={w} draft={draft} frozen={frozen} wheels={wheels} reloadWheels={reloadWheels} />;
    case 2:
      return <EnvStep w={w} draft={draft} frozen={frozen} wheels={wheels} />;
    case 3:
      return <ParamsStep w={w} draft={draft} frozen={frozen} />;
    case 4:
      return <BookStep w={w} draft={draft} frozen={frozen} />;
    case 5:
      return <ValidateStep w={w} draft={draft} frozen={frozen} />;
    case 6:
      return <DeployTxStep w={w} draft={draft} />;
    case 7:
      return <SwitchTxStep w={w} draft={draft} />;
    case 8:
      return <StartTxStep w={w} draft={draft} />;
  }
}

function footerText(d: WizardDraft): string {
  const dep = d.stepTx.deploy;
  if (dep.state === 'EXECUTED') return `已登记代次 #${dep.generation ?? '—'} · ①–⑤ 已冻结（永久只读）`;
  if (dep.state === 'UNKNOWN' || dep.state === 'IN_FLIGHT') return '登记结果待回执确认 · ①–⑤ 已冻结';
  return '草稿只保存在本浏览器会话 · 尚未登记';
}

function WizardBody({ w, wheels, reloadWheels }: { w: WizardState; wheels: WheelsState; reloadWheels: () => void }) {
  const draft = w.draft;
  const headRef = useRef<HTMLHeadingElement | null>(null);
  if (draft === null) {
    return (
      <p className="qp-note-line" data-testid="wizard-waiting">
        正在连接执行实例：草稿按 db_id / boot_seq 隔离，连接后加载…
      </p>
    );
  }
  const n = draft.step;
  const view = w.steps.find((s) => s.n === n);
  const go = (to: WizardStepNum) => {
    w.setStep(to);
    queueMicrotask(() => headRef.current?.focus());
  };
  const nextLocked = n < 8 ? (w.steps.find((s) => s.n === n + 1)?.lockReason ?? null) : null;
  return (
    <>
      <RestoredBanner w={w} />
      <WizardStepper steps={w.steps} onPick={go} />
      {!w.catalogLive ? (
        <p className="m-0 text-xs text-[var(--fg-3)]" data-testid="catalog-not-live">
          策略目录视图未就绪或已过期：依赖它的步骤保持锁定，等待实时快照。
        </p>
      ) : null}
      <section className="qp-panel-quiet flex flex-col gap-4 pb-4" data-testid={`step-panel-${n}`} aria-labelledby="wizard-step-title">
        <div className="qp-section-head">
          <h2 className="qp-section-title" id="wizard-step-title" tabIndex={-1} ref={headRef}>
            <span className="qp-section-num">{`0${n}`}</span>
            <span>
              {circled(n)} {STEP_TITLE[n]}
            </span>
          </h2>
          {view?.incomplete ? <span className="text-xs text-[var(--fg-3)]">{view.incomplete}</span> : null}
        </div>
        <StepBody w={w} draft={draft} wheels={wheels} reloadWheels={reloadWheels} />
      </section>
      <div className="flex flex-wrap items-center gap-3 border-t border-[var(--line)] pt-3">
        <span className="text-xs text-[var(--fg-2)]" data-testid="wizard-footer">
          {footerText(draft)}
        </span>
        <span className="ml-auto inline-flex gap-2">
          <Button disabled={n === 1} data-testid="wizard-prev" onClick={() => go((n - 1) as WizardStepNum)}>
            <UiIcon icon={ArrowLeft} size={16} />
            <span>上一步</span>
          </Button>
          <Button
            variant="primary"
            disabled={n === 8 || nextLocked !== null}
            title={nextLocked ?? undefined}
            data-testid="wizard-next"
            onClick={() => go((n + 1) as WizardStepNum)}
          >
            <span>下一步</span>
            <UiIcon icon={ArrowRight} size={16} />
          </Button>
        </span>
      </div>
    </>
  );
}

/** `/strategies/new` and `/strategies/:id/deploy`: one wizard kernel, eight verifiable steps, three independent writes. */
export function StrategyWizardPage(props: StrategyWizardPageProps) {
  const isNew = props.mode === 'new';
  const sid = isNew ? null : props.strategyId;
  const w = useWizard(isNew ? 'create' : 'deploy', sid);
  const { wheels, reload } = useWheels();
  const title = isNew ? '新建策略向导' : `登记新代次 · ${props.strategyId}`;
  return (
    <section aria-label={title} className="flex flex-col gap-5" data-testid="strategy-wizard" data-mode={isNew ? 'create' : 'deploy'}>
      <PageMasthead
        eyebrow={
          <>
            <Link to="/strategies" className="qp-section-link">
              策略与代次
            </Link>
            {isNew ? ' / 新建' : ` / ${props.strategyId} / 登记新代次`}
          </>
        }
        title={title}
        sub="①包与标识 ②环境 ③参数与触发计划 ④Book ⑤校验 ⑥登记 ⑦激活 ⑧启动：后步锁定有原因；⑥⑦⑧ 三次独立确认，草稿恢复后永不自动发送。"
        actions={
          <>
            <Link to={sid ? strategyHref(sid) : '/strategies'} className="qp-btn">
              <UiIcon icon={ArrowLeft} size={16} />
              <span>{sid ? '返回策略' : '返回策略列表'}</span>
            </Link>
            {w.touched ? (
              <Button variant="danger-outline" onClick={w.discard} data-testid="btn-discard-draft">
                <UiIcon icon={Trash2} size={16} />
                <span>放弃本地草稿</span>
              </Button>
            ) : null}
          </>
        }
      />
      <WizardBody w={w} wheels={wheels} reloadWheels={reload} />
    </section>
  );
}
