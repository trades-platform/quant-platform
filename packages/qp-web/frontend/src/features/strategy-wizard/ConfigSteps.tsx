import { ClipboardCheck, FlaskConical } from 'lucide-react';
import { useState } from 'react';

import { JsonDiff } from '@/components/domain/JsonDiff';
import { checkJsonText, JsonEditor } from '@/components/domain/JsonEditor';
import { TriggerPlanPanel, type TriggerPlanSummary } from '@/components/domain/TriggerPlanPanel';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import {
  computeParamsFingerprint,
  computeWizardFingerprint,
  editWizardBook,
  editWizardParams,
  recordParamsCheck,
  recordValidation,
  type WizardDraft,
} from '@/lib/domain';
import { cmpDec, fmtShareE8, isDecStr, sumDec } from '@/lib/num';

import type { WizardState } from './useWizard';
import { BookConfigError, bookConfigWire, checkParams, SHA256_RE, validateStrategySpec } from './wizardApi';

/** `path: message` → [path, message] for field-located server errors. */
function splitError(e: string): [string | null, string] {
  const i = e.indexOf(': ');
  return i > 0 && !/\s/.test(e.slice(0, i)) ? [e.slice(0, i), e.slice(i + 2)] : [null, e];
}

export function MessageList({ items, kind, testId }: { items: readonly string[]; kind: 'error' | 'warning'; testId: string }) {
  if (items.length === 0) return null;
  return (
    <ul className="m-0 flex flex-col gap-1 pl-0" data-testid={testId} role={kind === 'error' ? 'alert' : 'status'}>
      {items.map((e, i) => {
        const [path, msg] = splitError(e);
        return (
          <li key={`${i}:${e}`} className={kind === 'error' ? 'qp-field-err list-none' : 'list-none text-[13px] text-[var(--warn)]'} data-testid={`${testId}-item`}>
            {kind === 'error' ? '错误' : '警告'} · {path ? <code className="font-mono">{path}</code> : null}
            {path ? ' — ' : ''}
            {msg}
          </li>
        );
      })}
    </ul>
  );
}

export function ParamsStep({ w, draft, frozen }: { w: WizardState; draft: WizardDraft; frozen: boolean }) {
  const [busy, setBusy] = useState(false);
  const jsonOk = checkJsonText(draft.paramsText, { requireObject: true }).ok;
  const canRun = !frozen && !busy && jsonOk && SHA256_RE.test(draft.envId) && draft.entryPoint !== '';
  const check = draft.paramsCheck;
  const current = check !== null && draft.paramsCheckedFingerprint !== null && draft.paramsCheckedFingerprint === w.facts.paramsFp;

  const run = async () => {
    const at = w.draftRef.current;
    if (at === null) return;
    setBusy(true);
    const fp = await computeParamsFingerprint(at);
    const rec = await checkParams({ envId: at.envId, entryPoint: at.entryPoint, paramsText: at.paramsText });
    setBusy(false);
    const now = w.draftRef.current;
    if (now === null) return;
    const next = await recordParamsCheck(now, fp, rec);
    if (next !== null) w.update((d) => (d === now ? next : d));
  };

  return (
    <div className="qp-two-col">
      <div className="flex flex-col gap-3">
        <JsonEditor
          label="策略参数 params（原文）"
          value={draft.paramsText}
          requireObject
          readOnly={frozen}
          rows={14}
          testId="editor-params"
          onChange={(text) => w.update((d) => editWizardParams(d, text))}
        />
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" variant="primary" disabled={!canRun} data-testid="btn-check-params" onClick={() => void run()}>
            <UiIcon icon={FlaskConical} size={14} />
            <span>{busy ? '检查中…' : '运行 check-params'}</span>
          </Button>
          {!SHA256_RE.test(draft.envId) ? <span className="text-xs text-[var(--fg-3)]">需先在 ② 选定环境</span> : null}
        </div>
        <p className="m-0 text-xs text-[var(--fg-3)]">
          在封存环境内严格解码 Params 并规范化触发计划；包 / 入口点 / 环境或参数任一改动都会使检查结果失效。
        </p>
        {check !== null ? (
          <div className="flex flex-col gap-2" data-testid="check-result" data-ok={check.ok ? 'true' : 'false'} data-current={current ? 'true' : 'false'}>
            <p className="m-0 text-[13px]">
              {check.ok ? (current ? 'check-params 通过' : 'check-params 通过（但草稿已改动，需重新检查）') : 'check-params 未通过'}
              {check.ok ? ` · 错误 0 · 警告 ${check.warnings.length}` : ''}
            </p>
            <MessageList items={check.errors} kind="error" testId="check-errors" />
            <MessageList items={check.warnings} kind="warning" testId="check-warnings" />
            {check.paramsHash ? (
              <p className="m-0 text-xs text-[var(--fg-2)]">
                params_hash <code className="break-all font-mono">{check.paramsHash}</code>
              </p>
            ) : null}
            {check.capabilities.length > 0 ? (
              <p className="m-0 text-xs text-[var(--fg-2)]">能力 {check.capabilities.join(' · ')}</p>
            ) : null}
          </div>
        ) : null}
      </div>
      <section className="flex flex-col gap-2" aria-label="只读触发计划">
        <h3 className="m-0 text-[13px] font-semibold">只读触发计划</h3>
        <TriggerPlanPanel
          plan={check?.ok ? (check.summary as TriggerPlanSummary | null) : null}
          counters={null}
          planHash={check?.planHash ?? null}
          showCounters={false}
          sourceText="只读预览：由封存环境内 check-params 规范化生成，不可在页内编辑"
          missingText="尚未通过 check-params：触发计划由封存环境生成后在此只读显示。"
        />
      </section>
    </div>
  );
}

const E8_ONE = '100000000';

function shareSummary(text: string): { sum: string | null; problem: string | null } {
  try {
    const wire = bookConfigWire(text);
    const routes = wire['routes'];
    if (!Array.isArray(routes)) return { sum: null, problem: null };
    const shares: string[] = [];
    for (const r of routes) {
      const s = r !== null && typeof r === 'object' && !Array.isArray(r) ? (r as Record<string, unknown>)['share_e8'] : null;
      if (typeof s !== 'string' || !isDecStr(s)) return { sum: null, problem: 'routes[].share_e8 必须是整数' };
      shares.push(s);
    }
    return { sum: sumDec(shares), problem: null };
  } catch (err) {
    return { sum: null, problem: err instanceof BookConfigError ? err.message : null };
  }
}

export function BookStep({ w, draft, frozen }: { w: WizardState; draft: WizardDraft; frozen: boolean }) {
  const share = shareSummary(draft.bookText);
  return (
    <div className="flex flex-col gap-3">
      <JsonEditor
        label="book_config（原文）"
        value={draft.bookText}
        requireObject
        readOnly={frozen}
        rows={16}
        testId="editor-book"
        hint="原文直传；整数可写数字或十进制字符串，发送时按原始数字串转写，不经浮点。"
        onChange={(text) => w.update((d) => editWizardBook(d, text))}
      />
      <div className="flex flex-wrap gap-4 text-xs text-[var(--fg-2)]">
        <span data-testid="share-sum">
          routes share_e8 合计{' '}
          {share.sum === null ? '—' : `${fmtShareE8(share.sum)}（${share.sum}）`}
          {share.sum !== null && cmpDec(share.sum, E8_ONE) !== 0 ? ' · 必须等于 1（100000000）' : ''}
        </span>
        {share.problem ? <span className="qp-field-err">{share.problem}</span> : null}
        {draft.mode === 'deploy' && w.facts.baseBook ? <span>book 锁定为 {w.facts.baseBook}（登记新代次不得改变 book）</span> : null}
      </div>
      <p className="m-0 text-xs text-[var(--fg-3)]">
        网页不代填 ctx / scope；路由顺序、业务与算法白名单、账户是否存在由 ⑤ 服务端校验确认。
      </p>
    </div>
  );
}

/** deploy mode: environment / identity / config diff against the base generation. */
export function DeployDiff({ w, draft, params }: { w: WizardState; draft: WizardDraft; params: string | null }) {
  const base = w.base;
  if (draft.mode !== 'deploy') return null;
  if (base === null) return <p className="qp-empty-line m-0">基准代次尚未加载：无法显示差异。</p>;
  const row = (k: string, a: string, b: string) => (
    <tr key={k} data-kind={a === b ? 'same' : 'changed'}>
      <th scope="row" className="font-mono text-xs">
        {k}
      </th>
      <td className="break-all font-mono text-xs">{a}</td>
      <td className="break-all font-mono text-xs">{b || '—'}</td>
      <td className="text-xs">{a === b ? '未变' : '变更'}</td>
    </tr>
  );
  return (
    <section className="flex flex-col gap-3" data-testid="deploy-diff" aria-label={`与基准代次 #${base.generation} 的差异`}>
      <h3 className="m-0 text-[13px] font-semibold">与基准代次 #{base.generation}（{base.state}）的差异</h3>
      <div className="qp-table-wrap">
        <table className="qp-table" aria-label="代次身份与环境差异">
          <thead>
            <tr>
              <th scope="col">字段</th>
              <th scope="col">基准 #{base.generation}</th>
              <th scope="col">新代次草稿</th>
              <th scope="col">变化</th>
            </tr>
          </thead>
          <tbody>
            {row('wheel_sha256', base.wheel_sha256, draft.wheelSha256)}
            {row('entry_point', base.entry_point, draft.entryPoint)}
            {row('env_id', base.env_id, draft.envId)}
            {row('params_hash', base.params_hash, draft.paramsCheck?.paramsHash ?? '')}
            {row('book_cfg_hash', base.book_cfg_hash, draft.validation?.configSha256 ?? '')}
          </tbody>
        </table>
      </div>
      <JsonDiff title="参数差异" leftLabel={`#${base.generation}`} rightLabel="草稿" left={w.baseParams} right={params} testId="deploy-diff-params" />
      <JsonDiff title="book_config 差异" leftLabel={`#${base.generation}`} rightLabel="草稿" left={w.baseBook} right={draft.bookText} testId="deploy-diff-book" />
    </section>
  );
}

export function ValidateStep({ w, draft, frozen }: { w: WizardState; draft: WizardDraft; frozen: boolean }) {
  const [busy, setBusy] = useState(false);
  const check = draft.paramsCheck;
  const v = draft.validation;
  const current = v !== null && draft.validatedFingerprint !== null && draft.validatedFingerprint === w.facts.fullFp;
  const canRun = !frozen && !busy && check !== null && check.ok && check.paramsCanonical !== null && check.paramsHash !== null;

  const run = async () => {
    const at = w.draftRef.current;
    if (at === null || at.paramsCheck === null || at.paramsCheck.paramsCanonical === null || at.paramsCheck.paramsHash === null) return;
    setBusy(true);
    const fp = await computeWizardFingerprint(at);
    const rec = await validateStrategySpec({
      strategyId: at.strategyId,
      wheelSha256: at.wheelSha256,
      entryPoint: at.entryPoint,
      envId: at.envId,
      paramsCanonical: at.paramsCheck.paramsCanonical,
      paramsHash: at.paramsCheck.paramsHash,
      bookText: at.bookText,
      bookCfgHashHint: at.validation?.configSha256 ?? null,
    });
    setBusy(false);
    const now = w.draftRef.current;
    if (now === null) return;
    const next = await recordValidation(now, fp, rec);
    if (next !== null) w.update((d) => (d === now ? next : d));
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="qp-two-col">
        <JsonEditor label="params_canonical（将登记的规范化参数，只读）" value={check?.paramsCanonical ?? draft.paramsText} readOnly rows={8} testId="review-params" />
        <JsonEditor label="book_config（将登记的原文，只读）" value={draft.bookText} readOnly requireObject rows={8} testId="review-book" />
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button size="sm" variant="primary" disabled={!canRun} data-testid="btn-validate" onClick={() => void run()}>
          <UiIcon icon={ClipboardCheck} size={14} />
          <span>{busy ? '校验中…' : '运行服务端校验（strat_validate）'}</span>
        </Button>
        <span className="text-xs text-[var(--fg-3)]">无副作用：不登记、不激活、不启动。</span>
      </div>
      {v !== null ? (
        <div className="flex flex-col gap-2" data-testid="validate-result" data-valid={v.valid ? 'true' : 'false'} data-current={current ? 'true' : 'false'}>
          <p className="m-0 text-[13px]" role="status">
            {v.valid
              ? current
                ? '校验通过：可以登记。通过仅说明可登记，不等于已激活或已启动。'
                : '校验通过（但草稿已改动，需重新校验）'
              : `校验未通过 · 错误 ${v.errors.length}`}
          </p>
          <MessageList items={v.errors} kind="error" testId="validate-errors" />
          <MessageList items={v.warnings} kind="warning" testId="validate-warnings" />
          {v.configSha256 ? (
            <p className="m-0 text-xs text-[var(--fg-2)]">
              book_cfg_hash（qp-exec 规范化）<code className="break-all font-mono">{v.configSha256}</code>
            </p>
          ) : null}
        </div>
      ) : (
        <p className="qp-note-line m-0">尚未校验。</p>
      )}
      <DeployDiff w={w} draft={draft} params={draft.paramsText} />
    </div>
  );
}
