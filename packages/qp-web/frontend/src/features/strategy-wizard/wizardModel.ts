// Pure 8-step model: which steps are complete, which are reachable, and why a later step is locked.

import { checkJsonText } from '@/components/domain/JsonEditor';
import { draftFrozen, STRATEGY_ID_RE, type WizardDraft, type WizardStepNum } from '@/lib/domain';

import { bookIdOf, SHA256_RE } from './wizardApi';

export const STEP_NUMS: readonly WizardStepNum[] = [1, 2, 3, 4, 5, 6, 7, 8];

export const STEP_TITLE: Readonly<Record<WizardStepNum, string>> = {
  1: '包与标识',
  2: '环境',
  3: '参数与触发计划',
  4: 'Book 配置',
  5: '无副作用校验',
  6: '登记',
  7: '激活',
  8: '启动',
};

const CIRCLED = ['', '①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧'] as const;
export const circled = (n: WizardStepNum): string => CIRCLED[n];

export interface WizardFacts {
  /** fingerprints of the current draft (null while being computed). */
  readonly paramsFp: string | null;
  readonly fullFp: string | null;
  /** create mode: the live catalog is loaded (null = unknown) and whether strategy_id is already taken. */
  readonly catalogLive: boolean;
  readonly idTaken: boolean;
  /** deploy mode: the `book` id of the base generation (book must not change). */
  readonly baseBook: string | null;
  /** ⑧ is moot: the switch spawned the new generation already (desired RUNNING, active = registered generation). */
  readonly alreadyRunning: boolean;
}

/** `null` = complete; otherwise why the step is not complete yet. */
export function stepIncomplete(n: WizardStepNum, d: WizardDraft, f: WizardFacts): string | null {
  const frozen = draftFrozen(d);
  switch (n) {
    case 1: {
      if (!STRATEGY_ID_RE.test(d.strategyId)) return '策略 ID 不合法（字母开头，最多 64 个字母、数字、_ . -）';
      if (d.mode === 'create' && !frozen) {
        if (!f.catalogLive) return '策略目录未就绪：无法确认策略 ID 未被占用';
        if (f.idTaken) return `策略 ${d.strategyId} 已存在：请改用「登记新代次」`;
      }
      if (!SHA256_RE.test(d.wheelSha256)) return '尚未选择策略 wheel（需要 wheel SHA-256）';
      if (d.entryPoint === '') return '尚未选择入口点';
      return null;
    }
    case 2:
      return SHA256_RE.test(d.envId) ? null : '尚未选定环境：复用已封存环境或构建新环境';
    case 3:
      if (frozen) return null;
      if (d.paramsCheck !== null && !d.paramsCheck.ok) return 'check-params 未通过：按错误修改参数后重新检查';
      if (d.paramsCheckedFingerprint === null || d.paramsCheckedFingerprint !== f.paramsFp) {
        return '尚未运行 check-params（参数或上游包/环境改动后需重新检查）';
      }
      return null;
    case 4: {
      if (frozen) return null;
      const c = checkJsonText(d.bookText, { requireObject: true });
      if (!c.ok) return `book_config 不是合法 JSON 对象：第 ${c.line} 行第 ${c.col} 列 · ${c.message}`;
      const book = bookIdOf(d.bookText);
      if (book === null) return 'book_config 缺少 book 字段';
      if (d.mode === 'deploy' && f.baseBook !== null && book !== f.baseBook) {
        return `登记新代次不得改变 book（基准为 ${f.baseBook}，草稿为 ${book}）`;
      }
      return null;
    }
    case 5:
      if (frozen) return null;
      if (d.validation !== null && !d.validation.valid) return '服务端校验未通过：按错误修改后重新校验';
      if (d.validatedFingerprint === null || d.validatedFingerprint !== f.fullFp) {
        return '尚未通过服务端校验（任一上游改动后需重新校验）';
      }
      return null;
    case 6:
      return d.stepTx.deploy.state === 'EXECUTED' ? null : '尚未登记新代次';
    case 7:
      return d.stepTx.switch.state === 'EXECUTED' ? null : '尚未激活新代次';
    case 8:
      return d.stepTx.start.state === 'EXECUTED' || f.alreadyRunning ? null : '尚未启动';
  }
}

export type StepState = 'done' | 'current' | 'todo' | 'locked' | 'failed' | 'unknown';

export interface StepView {
  readonly n: WizardStepNum;
  readonly title: string;
  readonly state: StepState;
  readonly incomplete: string | null;
  /** Why the step cannot be opened yet (first incomplete earlier step). */
  readonly lockReason: string | null;
}

export function wizardSteps(d: WizardDraft, f: WizardFacts, current: WizardStepNum): StepView[] {
  const out: StepView[] = [];
  let blocker: string | null = null;
  for (const n of STEP_NUMS) {
    const incomplete = stepIncomplete(n, d, f);
    const tx = n === 6 ? d.stepTx.deploy : n === 7 ? d.stepTx.switch : n === 8 ? d.stepTx.start : null;
    let state: StepState;
    if (blocker !== null) state = 'locked';
    else if (n === current) state = 'current';
    else if (tx?.state === 'UNKNOWN') state = 'unknown';
    else if (tx?.state === 'REJECTED') state = 'failed';
    else if (incomplete === null) state = 'done';
    else state = 'todo';
    out.push({ n, title: STEP_TITLE[n], state, incomplete, lockReason: blocker });
    if (blocker === null && incomplete !== null) blocker = `先完成 ${circled(n)} ${STEP_TITLE[n]}：${incomplete}`;
  }
  return out;
}

/** The furthest step the operator may open (a restored draft resumes there, never beyond). */
export function furthestReachable(steps: readonly StepView[]): WizardStepNum {
  let last: WizardStepNum = 1;
  for (const s of steps) if (s.lockReason === null) last = s.n;
  return last;
}
