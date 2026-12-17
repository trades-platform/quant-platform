import { Link } from 'react-router';
import { Package, RefreshCw } from 'lucide-react';
import { useId } from 'react';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import { editWizardArtifact, strategyDeployHref, type WizardDraft } from '@/lib/domain';

import type { WheelOption } from './wizardApi';
import type { WizardState } from './useWizard';

export type WheelsState =
  | { readonly kind: 'loading' }
  | { readonly kind: 'ready'; readonly wheels: readonly WheelOption[] }
  | { readonly kind: 'error'; readonly code: string; readonly detail: string | null };

export function ToolError({ what, code, detail }: { what: string; code: string; detail: string | null }) {
  if (code === 'E_DEPLOY_UNCONFIGURED') {
    return (
      <div className="flex flex-col gap-2" role="status" data-testid="deploy-unconfigured">
        <p className="qp-why m-0">
          本 qp-web 未配置部署工具（<code>E_DEPLOY_UNCONFIGURED</code>）：网页无法{what}。请在主机上用 CLI 完成部署。
        </p>
        <CliCommandCard title="部署工具 · CLI" command="qp deploy list" />
      </div>
    );
  }
  return (
    <p className="qp-why m-0" role="alert">
      {what}失败 · <code>{code}</code>
      {detail ? ` · ${detail}` : ''}
    </p>
  );
}

/** The wheel actually picked: by file name when known, otherwise by SHA-256 (deploy-mode pre-fill). */
export function pickedWheel(draft: WizardDraft, wheels: WheelsState): WheelOption | null {
  if (wheels.kind !== 'ready') return null;
  return (
    wheels.wheels.find((w) => w.sha256 === draft.wheelSha256 && (draft.wheel === '' || w.wheel === draft.wheel)) ?? null
  );
}

export function PackageStep({
  w,
  draft,
  frozen,
  wheels,
  reloadWheels,
}: {
  w: WizardState;
  draft: WizardDraft;
  frozen: boolean;
  wheels: WheelsState;
  reloadWheels: () => void;
}) {
  const idId = useId();
  const wheelId = useId();
  const epId = useId();
  const picked = pickedWheel(draft, wheels);
  const eps = picked?.entryPoints ?? [];
  const epKnown = eps.some((e) => e.value === draft.entryPoint);

  return (
    <div className="flex flex-col gap-4">
      <div className="qp-field">
        <label htmlFor={idId} className="qp-label">
          策略 ID
        </label>
        {draft.mode === 'deploy' ? (
          <p className="m-0 inline-flex items-center gap-2" id={idId}>
            <code className="font-mono" data-testid="locked-strategy-id">
              {draft.strategyId}
            </code>
            <span className="text-xs text-[var(--fg-3)]">登记新代次：身份锁定，不可修改</span>
          </p>
        ) : (
          <Input
            id={idId}
            className="font-mono"
            value={draft.strategyId}
            maxLength={64}
            autoComplete="off"
            spellCheck={false}
            disabled={frozen}
            data-testid="input-strategy-id"
            onChange={(e) => {
              const v = e.currentTarget.value;
              w.update((d) => editWizardArtifact(d, { strategyId: v }));
            }}
          />
        )}
        {draft.mode === 'create' && !frozen && w.facts.idTaken ? (
          <p className="qp-why m-0" data-testid="id-taken">
            策略 {draft.strategyId} 已存在 ·{' '}
            <Link className="qp-inline-link" to={strategyDeployHref(draft.strategyId)}>
              改为登记新代次
            </Link>
          </p>
        ) : null}
      </div>

      <div className="flex flex-wrap items-end gap-4">
        <div className="qp-field">
          <label htmlFor={wheelId} className="qp-label inline-flex items-center gap-2">
            <UiIcon icon={Package} size={16} />
            <span>策略 wheel（主机 wheelhouse）</span>
          </label>
          <NativeSelect
            id={wheelId}
            value={picked ? picked.wheel : ''}
            disabled={frozen || wheels.kind !== 'ready'}
            data-testid="select-wheel"
            onChange={(e) => {
              const name = e.currentTarget.value;
              const wh = wheels.kind === 'ready' ? (wheels.wheels.find((x) => x.wheel === name) ?? null) : null;
              w.update((d) =>
                editWizardArtifact(d, {
                  wheel: wh?.wheel ?? '',
                  wheelSha256: wh?.sha256 ?? '',
                  entryPoint: wh && wh.entryPoints.length === 1 ? (wh.entryPoints[0]?.value ?? '') : '',
                }),
              );
            }}
          >
            <option value="">— 选择 wheel —</option>
            {wheels.kind === 'ready'
              ? wheels.wheels.map((wh) => (
                  <option key={wh.wheel} value={wh.wheel} disabled={!wh.usable}>
                    {wh.wheel}
                    {wh.usable ? '' : `（不可用：${wh.error ?? '元数据无效'}）`}
                  </option>
                ))
              : null}
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={epId} className="qp-label">
            入口点（entry point）
          </label>
          <NativeSelect
            id={epId}
            value={draft.entryPoint}
            disabled={frozen || (eps.length === 0 && draft.entryPoint === '')}
            data-testid="select-entry"
            onChange={(e) => {
              const v = e.currentTarget.value;
              w.update((d) => editWizardArtifact(d, { entryPoint: v }));
            }}
          >
            <option value="">— 选择入口点 —</option>
            {eps.map((ep) => (
              <option key={ep.value} value={ep.value}>
                {ep.name === ep.value ? ep.value : `${ep.name} · ${ep.value}`}
              </option>
            ))}
            {draft.entryPoint !== '' && !epKnown ? <option value={draft.entryPoint}>{draft.entryPoint}（基准代次）</option> : null}
          </NativeSelect>
        </div>
        <Button size="sm" onClick={reloadWheels} disabled={wheels.kind === 'loading'}>
          <UiIcon icon={RefreshCw} size={14} />
          <span>重新扫描</span>
        </Button>
      </div>

      {wheels.kind === 'loading' ? <p className="qp-note-line m-0">正在扫描 wheelhouse（仅读元数据，不执行策略代码）…</p> : null}
      {wheels.kind === 'error' ? <ToolError what="列出策略 wheel" code={wheels.code} detail={wheels.detail} /> : null}
      {wheels.kind === 'ready' && wheels.wheels.length === 0 ? <p className="qp-note-line m-0">wheelhouse 中没有策略 wheel。</p> : null}

      <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" aria-label="制品摘要">
        <dt className="text-xs text-[var(--fg-2)]">wheel SHA-256</dt>
        <dd className="m-0 break-all font-mono font-semibold text-[var(--fg)]" data-testid="wheel-sha">
          {draft.wheelSha256 || '—'}
        </dd>
        <dt className="text-xs text-[var(--fg-2)]">发行包</dt>
        <dd className="m-0 font-mono">{picked ? `${picked.dist ?? '—'} ${picked.version ?? ''}` : '—'}</dd>
        <dt className="text-xs text-[var(--fg-2)]">入口点</dt>
        <dd className="m-0 font-mono">{draft.entryPoint || '—'}</dd>
      </dl>
      <p className="m-0 text-xs text-[var(--fg-3)]">网页不打包 wheel、不执行策略代码；列表来自主机 wheelhouse 的元数据扫描。</p>
    </div>
  );
}
