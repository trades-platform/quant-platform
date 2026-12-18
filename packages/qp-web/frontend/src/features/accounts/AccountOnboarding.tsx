import { ShieldAlert, UserPlus } from 'lucide-react';
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { Link } from 'react-router';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { FixedInput } from '@/components/domain/FixedInput';
import { StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { Input } from '@/components/ui/Input';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink, useView } from '@/hooks/useRealtime';
import { newRequestKey } from '@/lib/writes';

import {
  BIZ_OPTIONS,
  buildOnboardParams,
  CREDIT_FAILCLOSED_TEXT,
  fetchOnboardState,
  formProblem,
  onboardBlockReason,
  onboardCtx,
  rollbackTarget,
  submitOnboard,
  type OnboardAccountType,
  type OnboardForm,
  type OnboardReply,
  type OnboardResult,
  type OnboardState,
} from './onboardApi';

const ERROR_TEXT: Readonly<Record<string, string>> = {
  E_STALE_CTX: '执行实例状态已变化：请刷新平台状态后重新审批',
  E_LIFECYCLE_LOCKED: '平台停机或状态不确定，禁止变更配置',
  E_CONFLICT: 'qp.toml 已被修改或请求键冲突：请刷新后重新审批',
  E_ACCOUNT_EXISTS: '该账户已在 qp.toml 中托管',
  E_CONFIG_LAYOUT: 'qp.toml 的账户不是 [[exec.accounts]] 表数组形式：请先手工改写后重试',
  E_CONFIG_INJECTION: '生成的配置语义校验未通过，已拒绝写入（已记审计）',
  E_INVALID_PARAMS: '字段不合规，已拒绝写入',
  E_ACCOUNT_ONBOARD_UNCONFIGURED: '账户托管工具未启用（[web].account_onboarding = false）',
};

const sha12 = (sha: string | null | undefined) => (sha ? `${sha.slice(0, 12)}…` : '—');

interface Target {
  readonly accountId: string | null;
  readonly reportedType: string | null;
}

/** 「托管接入与审批」: unmanaged accounts, the Tier-A onboarding dialog and the restart / rollback guidance. */
export function AccountOnboarding() {
  const [reply, setReply] = useState<OnboardReply<OnboardState> | null>(null);
  const [target, setTarget] = useState<Target | null>(null);
  const link = useLink();
  // Keeps runtime_info subscribed so the link knows the lifecycle (DRAINING / STOPPING lock the write).
  useView('runtime_info');

  const enabled = link.meta?.web.account_onboarding === true;

  const refresh = useCallback(async () => {
    setReply(await fetchOnboardState());
  }, []);
  useEffect(() => {
    if (!enabled) return undefined;
    let alive = true;
    void fetchOnboardState().then((r) => {
      if (alive) setReply(r);
    });
    return () => {
      alive = false;
    };
  }, [enabled]);

  const block = onboardBlockReason({ meta: link.meta, lifecycle: link.lifecycle, writesLocked: link.writesLocked });
  const state = enabled && reply?.ok ? reply.value : null;

  return (
    <SubSection testId="account-onboarding" icon={UserPlus} title="托管接入与审批" stale={false}>
      {link.meta && !enabled ? (
        <p className="qp-note-line" data-testid="onboard-unavailable">
          <StatusPill kind="DISABLED" text="账户托管工具未启用" />
          <span>在 qp.toml 设置 [web].account_onboarding = true 后重启 qp-web（qp up --web-only）。</span>
        </p>
      ) : null}
      {enabled && reply === null ? <p className="qp-empty-line">正在读取 qp.toml 托管状态…</p> : null}
      {enabled && reply !== null && !reply.ok ? (
        <p className="qp-note-line" data-testid="onboard-unavailable">
          <StatusPill kind="UNOBSERVED" text={ERROR_TEXT[reply.code] ?? `托管状态不可用 · ${reply.code}`} />
        </p>
      ) : null}
      {state ? (
        <>
          <RestartBanner state={state} />
          <div className="qp-stack" data-testid="onboard-discovery">
            <p className="qp-note-line">
              {state.gateway_discovery.state === 'UNOBSERVED' ? (
                <StatusPill kind="UNOBSERVED" text="UNOBSERVED（待网关 #40 发现接口接入）" />
              ) : (
                <StatusPill kind={state.gateway_discovery.state === 'OK' ? 'OK' : 'WARN'} text={state.gateway_discovery.state} />
              )}
              <span>网关自动发现待 qmt-gateway#40 接入；可人工填报账户发起同一审批流。</span>
            </p>
            {state.gateway_discovery.items.length > 0 ? (
              <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="网关已映射未托管账户">
                <table className="qp-table">
                  <thead>
                    <tr>
                      <th>账户</th>
                      <th>网关上报参考（只读，不预填）</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {state.gateway_discovery.items.map((it) => (
                      <tr key={it.account_id}>
                        <td className="font-mono">{it.account_id}</td>
                        <td>{it.reported_account_type ?? '—'}</td>
                        <td>
                          <Button
                            size="sm"
                            disabled={block !== null}
                            onClick={() => setTarget({ accountId: it.account_id, reportedType: it.reported_account_type ?? null })}
                          >
                            发起托管…
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant="danger"
                disabled={block !== null}
                aria-describedby={block ? 'onboard-block' : undefined}
                onClick={() => setTarget({ accountId: null, reportedType: null })}
                data-testid="onboard-manual"
              >
                <UiIcon icon={UserPlus} size={14} />
                <span>手动发起托管…</span>
              </Button>
              {block ? (
                <span id="onboard-block" className="qp-why" role="status">
                  {block}
                </span>
              ) : null}
            </div>
            <p className="m-0 text-xs text-[var(--fg-3)]">
              磁盘 qp.toml <code className="font-mono">{sha12(state.disk_config_sha256)}</code> · exec 配置 磁盘{' '}
              <code className="font-mono">{sha12(state.disk_exec_config_sha256 ?? null)}</code> / 运行中{' '}
              <code className="font-mono">{sha12(state.live_config_sha256)}</code> · 已托管 {state.disk_accounts.length} 个账户
            </p>
          </div>
        </>
      ) : null}
      {state && target ? (
        <OnboardDialog
          state={state}
          target={target}
          block={block}
          onClose={() => {
            setTarget(null);
            void refresh();
          }}
        />
      ) : null}
    </SubSection>
  );
}

function RestartBanner({ state }: { state: OnboardState }) {
  if (!state.pending_restart && state.accept_pending === null) return null;
  const pendingIds = (state.accept_pending?.items ?? []).map((a) => a.account_id).filter((x): x is string => !!x);
  const prev = rollbackTarget(state);
  const credit = (state.accept_pending?.items ?? []).some((a) => a.account_type === 'CREDIT');
  return (
    <div className="qp-stack" role="alert" data-testid="onboard-restart-banner">
      <p className="qp-why">
        qp.toml 已写入新账户 {pendingIds.length > 0 ? pendingIds.join('、') : '（见审计）'}（SHA256 变更{' '}
        {sha12(state.disk_config_sha256)}），尚未生效。须在终端人工执行 qp down &amp;&amp; qp up --accept-config 使托管生效；网页「启动平台」在接受前会被 qp exec run 预检以 BOOT_REFUSED 拒绝。{' '}
        <Link to="/control" className="qp-inline-link">
          前往控制台停机
        </Link>
      </p>
      <CliCommandCard title="重启并接受配置" command="qp down && qp up --accept-config" />
      <p className="qp-note-line">
        若重启后 qp-exec 因网关 E_FORBIDDEN{'{unexpected}'}（账户未在网关授权）无法连接，执行回滚后重新 qp up --accept-config。
      </p>
      <CliCommandCard title="回滚最近一次托管" command={`qp account rollback --to ${prev ?? '<prev_sha256>'}`} />
      {credit ? <p className="qp-why">{CREDIT_FAILCLOSED_TEXT}</p> : null}
    </div>
  );
}

const EMPTY_FORM = (accountId: string | null): OnboardForm => ({
  account_id: accountId ?? '',
  account_type: null,
  entity_id: '',
  capital_cap_e4: null,
  enabled_biz: [],
  fee_confirmed: false,
  gateway_confirmed: false,
  credit_ack: false,
  typed: '',
});

function OnboardDialog({
  state,
  target,
  block,
  onClose,
}: {
  state: OnboardState;
  target: Target;
  block: string | null;
  onClose: () => void;
}) {
  const link = useLink();
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const ids = { account: useId(), entity: useId(), typed: useId(), why: useId() };
  // Frozen when the dialog opens: one request key and one expected sha per review.
  const [frozen] = useState(() => ({ requestKey: newRequestKey(), sha: state.disk_config_sha256 }));
  const [form, setForm] = useState<OnboardForm>(() => EMPTY_FORM(target.accountId));
  const [inFlight, setInFlight] = useState(false);
  const [outcome, setOutcome] = useState<OnboardReply<OnboardResult> | null>(null);
  const set = (patch: Partial<OnboardForm>) => setForm((f) => ({ ...f, ...patch }));

  const problem = block ?? formProblem(form);
  const live = link.meta?.exec.state === 'live';

  const submit = async () => {
    const params = buildOnboardParams(form, state.fee_schedule.schedule_id);
    if (params === null || block !== null || inFlight) return;
    setInFlight(true);
    const r = await submitOnboard({
      ctx: onboardCtx(link.meta),
      request_key: frozen.requestKey,
      expected_config_sha256: frozen.sha,
      params,
    });
    setInFlight(false);
    setOutcome(r);
  };

  return (
    <Dialog
      open
      tier="A"
      title="托管新账户（写入 qp.toml）"
      titleIcon={<UiIcon icon={ShieldAlert} size={16} />}
      inFlight={inFlight}
      initialFocusRef={cancelRef}
      onClose={() => onClose()}
      testId="onboard-dialog"
      description={
        <span>
          只向 qp.toml 追加一个 [[exec.accounts]]，不触发热加载；
          {live ? '写入后需人工重启 qp-exec 方可生效。' : '下次启动前需 qp up --accept-config 人工接受。'}
        </span>
      }
      footer={
        outcome?.ok ? (
          <Button variant="primary" onClick={onClose} data-testid="onboard-done">
            关闭
          </Button>
        ) : (
          <>
            <Button ref={cancelRef} onClick={onClose} disabled={inFlight} data-testid="onboard-cancel">
              取消
            </Button>
            <Button
              variant="danger"
              disabled={problem !== null || inFlight}
              aria-describedby={problem ? ids.why : undefined}
              onClick={() => void submit()}
              data-testid="onboard-submit"
            >
              确认写入 qp.toml
            </Button>
          </>
        )
      }
    >
      {outcome?.ok ? (
        <p className="qp-note-line" role="status" data-testid="onboard-result" data-outcome="WRITTEN">
          已写入账户 {outcome.value.account_id}：qp.toml {sha12(outcome.value.prev_config_sha256)} →{' '}
          {sha12(outcome.value.new_config_sha256)}。尚未生效，须 qp down &amp;&amp; qp up --accept-config。
        </p>
      ) : (
        <div className="qp-stack">
          <div className="qp-two-col">
            <span className="qp-field">
              <label htmlFor={ids.account} className="qp-label">
                账户 ID
              </label>
              <Input
                id={ids.account}
                value={form.account_id}
                readOnly={target.accountId !== null}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => set({ account_id: e.currentTarget.value })}
                data-testid="onboard-account-id"
              />
            </span>
            <span className="qp-field">
              <label htmlFor={ids.entity} className="qp-label">
                主体 ID（entity_id，无默认值）
              </label>
              <Input
                id={ids.entity}
                value={form.entity_id}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => set({ entity_id: e.currentTarget.value })}
                data-testid="onboard-entity-id"
              />
            </span>
          </div>
          {target.reportedType ? (
            <p className="m-0 text-xs text-[var(--fg-3)]">网关上报类型（仅供参考，不预填）：{target.reportedType}</p>
          ) : null}
          <fieldset className="qp-field" data-testid="onboard-account-type">
            <legend className="qp-label">账户类型（必须人工选择）</legend>
            {(['STOCK', 'CREDIT'] as const).map((t: OnboardAccountType) => (
              <label key={t} className="inline-flex items-center gap-2">
                <input
                  type="radio"
                  name="onboard-account-type"
                  value={t}
                  checked={form.account_type === t}
                  onChange={() => set({ account_type: t, enabled_biz: [], credit_ack: false })}
                />
                <span>{t}</span>
              </label>
            ))}
          </fieldset>
          <FixedInput
            label="资本上限（元，精确到 0.0001，无默认值）"
            scale={4}
            min="1"
            onValue={(v) => set({ capital_cap_e4: v })}
          />
          <fieldset className="qp-field" data-testid="onboard-biz">
            <legend className="qp-label">允许业务（enabled_biz）</legend>
            {form.account_type === null ? <span className="text-xs text-[var(--fg-3)]">先选择账户类型</span> : null}
            {(form.account_type ? BIZ_OPTIONS[form.account_type] : []).map((b) => (
              <label key={b} className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={form.enabled_biz.includes(b)}
                  onChange={(e) =>
                    set({
                      enabled_biz: e.currentTarget.checked ? [...form.enabled_biz, b] : form.enabled_biz.filter((x) => x !== b),
                    })
                  }
                />
                <span className="font-mono">{b}</span>
              </label>
            ))}
          </fieldset>
          <div className="qp-field" data-testid="onboard-fees">
            <span className="qp-label">费率方案 {state.fee_schedule.schedule_id}</span>
            <ul className="m-0 text-xs">
              {state.fee_schedule.components.map((c) => (
                <li key={`${c.name}:${c.side}`} className="font-mono">
                  {c.name} {c.side} rate_e8={c.rate_e8} min_e4={c.min_e4}
                </li>
              ))}
            </ul>
            <label className="qp-ack-box">
              <input
                type="checkbox"
                checked={form.fee_confirmed}
                onChange={(e) => set({ fee_confirmed: e.currentTarget.checked })}
                data-testid="onboard-fee-ack"
              />
              <span>我已核对该账户适用上述费率方案（{state.fee_schedule.schedule_id}）</span>
            </label>
          </div>
          <div className="qp-field" data-testid="onboard-gateway">
            <span className="qp-label">网关授权（平台无法校验，由审批人确认）</span>
            <ul className="m-0 font-mono text-xs">
              {state.gateway_identities.map((g) => (
                <li key={g}>{g}</li>
              ))}
            </ul>
            <label className="qp-ack-box">
              <input
                type="checkbox"
                checked={form.gateway_confirmed}
                onChange={(e) => set({ gateway_confirmed: e.currentTarget.checked })}
                data-testid="onboard-gateway-ack"
              />
              <span>
                我已在网关为上述三个身份的 allowed_accounts 加入该账户。未授权将导致重启后所有账户连接失败（网关 Hello 报
                E_FORBIDDEN{'{unexpected}'}）。
              </span>
            </label>
          </div>
          {form.account_type === 'CREDIT' ? (
            <div className="qp-why" role="alert" data-testid="onboard-credit">
              <p className="m-0">仅开放担保品买卖（COLLATERAL_BUY / COLLATERAL_SELL）。{CREDIT_FAILCLOSED_TEXT}</p>
              <label className="qp-ack-box">
                <input
                  type="checkbox"
                  checked={form.credit_ack}
                  onChange={(e) => set({ credit_ack: e.currentTarget.checked })}
                  data-testid="onboard-credit-ack"
                />
                <span>我已知晓 CREDIT 账户买入 fail-closed 的影响</span>
              </label>
            </div>
          ) : null}
          <span className="qp-field">
            <label htmlFor={ids.typed} className="qp-label">
              输入账户 ID 或 ONBOARD 确认
            </label>
            <Input
              id={ids.typed}
              value={form.typed}
              autoComplete="off"
              spellCheck={false}
              onChange={(e) => set({ typed: e.currentTarget.value })}
              data-testid="onboard-typed"
            />
          </span>
          {outcome && !outcome.ok ? (
            <p className="qp-why" role="alert" data-testid="onboard-error">
              {ERROR_TEXT[outcome.code] ?? '写入被拒绝'} · {outcome.code}
              {outcome.field ? ` · ${outcome.field}` : ''}
            </p>
          ) : null}
          {problem ? (
            <p id={ids.why} className="qp-why" role="status" data-testid="onboard-why">
              {problem}
            </p>
          ) : null}
          <p className="m-0 text-xs text-[var(--fg-3)]">
            请求键（审阅时冻结）<code className="break-all font-mono">{frozen.requestKey}</code>
          </p>
        </div>
      )}
    </Dialog>
  );
}
