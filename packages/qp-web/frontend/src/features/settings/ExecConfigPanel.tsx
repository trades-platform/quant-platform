// /settings "执行配置（Tier 2-X）": stage -> apply exec-scope overrides (algos, capital caps per account, data.enabled,
// sim items) into qp.managed.toml, then the accept step. qp-exec boots an exec-scope change only once it is accepted
// (run/config_accept.json): in the terminal (`qp up --accept-config`) or, with [web].config_management = "web_accept",
// here — qp-exec stopped, typed `ACCEPT <sha8>` (Tier A), CAS on the seq watermark and fingerprints.

import { DoorOpen, ShieldCheck } from 'lucide-react';
import { useId, useRef, useState } from 'react';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { StatusPill } from '@/components/domain/StatusPill';
import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { Notice, type NoticeTone } from '@/components/ui/Notice';
import { Textarea } from '@/components/ui/Textarea';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink } from '@/hooks/useRealtime';
import { acceptErrorText, postConfigAccept } from '@/lib/api';
import { newRequestKey } from '@/lib/writes';

import { fmtValue, kindChange, kindText, type AcceptChange, type ConfigState, type StateKey } from './settingsApi';

const sha12 = (sha: string | null | undefined) => (sha ? `${sha.slice(0, 12)}…` : '—');

export interface ExecWriter {
  readonly busy: string | null;
  readonly block: string | null;
  run(op: 'stage' | 'revert', body: Readonly<Record<string, unknown>>): Promise<unknown>;
}

function groupOf(row: StateKey): string {
  if (row.section === 'exec.accounts') return '账户资金上限';
  if (row.section === 'sim.instruments') return `模拟合约 ${row.index ?? ''}`;
  if (row.section === 'sim' || row.key === 'platform.trading_day') return '模拟环境';
  return '执行';
}

function Field({
  id,
  row,
  value,
  disabled,
  onChange,
}: {
  id: string;
  row: StateKey;
  value: string;
  disabled: boolean;
  onChange: (v: string) => void;
}) {
  const info = row.managed_kind;
  const testId = `exec-input-${row.managed_key ?? row.key}`;
  if (!info) return null;
  if (info.kind === 'bool' || info.kind === 'enum') {
    const options = info.kind === 'bool' ? ['true', 'false'] : info.choices;
    return (
      <NativeSelect id={id} value={value} disabled={disabled} onChange={(e) => onChange(e.currentTarget.value)} data-testid={testId}>
        {options.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </NativeSelect>
    );
  }
  if (info.kind === 'names' || info.kind === 'days' || info.kind === 'symbols') {
    return (
      <Textarea id={id} rows={2} spellCheck={false} className="font-mono" disabled={disabled} value={value} onChange={(e) => onChange(e.currentTarget.value)} data-testid={testId} />
    );
  }
  return (
    <Input
      id={id}
      className="tabular-nums"
      inputMode={info.kind === 'int' ? 'numeric' : 'text'}
      disabled={disabled}
      value={value}
      placeholder={info.kind === 'int' ? `${info.min}–${info.max}` : info.kind === 'hms' ? 'HH:MM:SS' : info.kind === 'day' ? 'YYYYMMDD' : ''}
      onChange={(e) => onChange(e.currentTarget.value.trim())}
      data-testid={testId}
    />
  );
}

/** Generic editor over every writable exec-scope row of `qp config state`. */
export function ExecConfigEditor({ st, w }: { st: ConfigState; w: ExecWriter }) {
  const idBase = useId();
  const rows = st.keys.filter((k) => k.managed_kind?.scope === 'exec' && k.managed_key && k.tier !== '3');
  const [form, setForm] = useState<Record<string, string>>(() =>
    Object.fromEntries(rows.map((r) => [r.managed_key ?? r.key, kindText(r.managed_kind?.kind ?? 'int', r.effective_value)])),
  );
  const [problem, setProblem] = useState<string | null>(null);
  const merged = st.merged !== false;
  const locked = !merged ? '覆盖文件无效：先修复（见上方）' : st.pending ? '已有待应用的暂存变更：先应用或丢弃' : w.block;
  if (rows.length === 0) return <p className="qp-empty-line">当前配置下没有可在网页修改的执行配置项。</p>;

  function stage() {
    const changes = [];
    for (const row of rows) {
      const key = row.managed_key ?? row.key;
      if (!row.web_writable || !row.managed_kind) continue;
      const c = kindChange(key, row.managed_kind, form[key] ?? '', row.effective_value);
      if (c === null) continue;
      if ('problem' in c) {
        setProblem(c.problem);
        return;
      }
      changes.push(c.change);
    }
    if (changes.length === 0) {
      setProblem('没有改动（与当前生效值相同）');
      return;
    }
    setProblem(null);
    void w.run('stage', { expected: { base_sha256: st.base_sha256, managed_sha256: st.managed_sha256 }, changes });
  }

  return (
    <div className="flex flex-col gap-3" data-testid="exec-config-editor">
      <p className="qp-note-line">
        下调资金上限低于已激活策略的分配时，qp-exec 启动会以 BOOT_REFUSED 拒绝（原因见启动拒绝回显）；模拟环境下资金上限同时决定模拟柜台初始现金。
      </p>
      <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="Tier 2-X 执行配置">
        <table className="qp-table table-fixed w-full min-w-[960px]">
          <thead>
            <tr>
              <th>分组</th>
              <th>键</th>
              <th>基线（qp.toml）</th>
              <th>覆盖</th>
              <th>生效</th>
              <th>运行中</th>
              <th>新值</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const key = row.managed_key ?? row.key;
              const id = `${idBase}-${key}`;
              const overridden = row.managed_value !== null && row.managed_value !== undefined;
              return (
                <tr key={key} data-key={key} data-writable={row.web_writable ? 'true' : 'false'}>
                  <td>{groupOf(row)}</td>
                  <td>
                    <label htmlFor={id}>
                      <code className="text-[12px]">{key}</code>
                    </label>
                    {row.inactive ? <span className="qp-muted text-[11px]"> 未生效：{row.inactive_reason}</span> : null}
                  </td>
                  <td>
                    <code>{fmtValue(row.base_value)}</code>
                  </td>
                  <td>
                    <code>{fmtValue(row.managed_value)}</code>
                    {row.managed_status === 'inactive' ? <span className="qp-muted text-[11px]"> 未生效覆盖</span> : null}
                  </td>
                  <td>
                    <code>{fmtValue(row.effective_value)}</code>
                  </td>
                  <td>
                    <code>{fmtValue(row.running_value)}</code>
                  </td>
                  <td>
                    <Field
                      id={id}
                      row={row}
                      value={form[key] ?? ''}
                      disabled={!row.web_writable || locked !== null}
                      onChange={(v) => setForm((f) => ({ ...f, [key]: v }))}
                    />
                  </td>
                  <td>
                    {overridden ? (
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={w.busy !== null || w.block !== null || Boolean(st.pending)}
                        onClick={() => void w.run('revert', { expected: { base_sha256: st.base_sha256, managed_sha256: st.managed_sha256 }, key })}
                        data-testid={`exec-revert-${key}`}
                      >
                        恢复基线
                      </Button>
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {problem ? (
        <p className="qp-field-err" role="alert" data-testid="exec-config-problem">
          {problem}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="primary" disabled={locked !== null || w.busy !== null} title={locked ?? undefined} onClick={stage} data-testid="exec-stage">
          <span>{w.busy === 'stage' ? '校验中…' : '暂存执行配置变更'}</span>
        </Button>
        {locked ? <span className="qp-muted text-[12px]">{locked}</span> : null}
      </div>
    </div>
  );
}

function changeLine(c: AcceptChange): string {
  if (c.action === 'ONBOARD_ACCOUNT') {
    return `托管账户 ${c.account_id ?? ''}（${c.account_type ?? ''}，主体 ${c.entity_id ?? ''}，capital_cap_e4 ${c.capital_cap_e4 ?? ''}，enabled_biz ${(c.enabled_biz ?? []).join(', ')}）`;
  }
  if (c.action === 'ROLLBACK_ONBOARD') return `撤销账户托管 ${c.account_id ?? ''}`;
  const keys = (c.changes ?? []).map((d) => `${d.key}: ${fmtValue(d.before)} → ${fmtValue(d.after)}`).join('；');
  return `${c.action} ${keys}`;
}

/** What the Tier-A confirmation accepts: every pending change, and every field of each onboarded account. */
function AcceptDiff({ pending }: { pending: readonly AcceptChange[] }) {
  const onboarded = pending.filter((c) => c.action === 'ONBOARD_ACCOUNT');
  return (
    <>
      <p className="m-0">将接受以下变更：</p>
      <ul className="m-0 pl-5" data-testid="accept-dialog-changes">
        {pending.map((c) => (
          <li key={`${c.log}:${c.audit_id}`}>
            <code>{c.seq ? `seq ${c.seq}` : 'legacy'}</code> {changeLine(c)}
          </li>
        ))}
      </ul>
      {onboarded.length > 0 ? (
        <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="新增托管账户">
          <table className="qp-table" data-testid="accept-dialog-accounts">
            <thead>
              <tr>
                <th>account_id</th>
                <th>account_type</th>
                <th>entity_id</th>
                <th className="is-num">capital_cap_e4</th>
                <th>enabled_biz</th>
              </tr>
            </thead>
            <tbody>
              {onboarded.map((c) => (
                <tr key={c.audit_id} data-account={c.account_id ?? ''}>
                  <td className="font-mono">{c.account_id}</td>
                  <td>{c.account_type}</td>
                  <td className="font-mono">{c.entity_id}</td>
                  <td className="is-num">{c.capital_cap_e4}</td>
                  <td>{(c.enabled_biz ?? []).join(', ')}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </>
  );
}

const ACCEPT_CMD = ['# stop qp-exec first (Control page: shutdown, or `qp down --wait 60`), then', 'qp up --accept-config --config <qp.toml>'].join('\n');

/** Pending exec-scope changes and their acceptance (Tier A on the web; terminal command otherwise). */
export function AcceptPanel({ st, onChanged }: { st: ConfigState; onChanged: () => Promise<void> | void }) {
  const a = st.accept;
  const link = useLink();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const [gateway, setGateway] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ tone: NoticeTone; text: string } | null>(null);
  const frozen = useRef<{ key: string; sig: string } | null>(null);
  const inputId = useId();
  if (!a) return null;
  if (!a.required) {
    return (
      <p className="qp-note-line" data-testid="accept-clear">
        <StatusPill kind="OK" text="执行配置已接受" />
        <span>
          水位 seq {a.accepted_upto_seq}
          {a.snapshot ? ` · ${a.snapshot.origin === 'web' ? '网页' : '终端'}接受（${a.snapshot.kind}）` : ''}
        </span>
        <Notice tone={notice?.tone ?? 'ok'} text={notice?.text ?? null} />
      </p>
    );
  }
  const webAccept = st.config_management === 'web_accept';
  const state = link.meta?.exec.state;
  const offline = (state === 'not_running' || state === 'stopped_clean') && link.meta?.exec.start.reason === null;
  const sha8 = (a.exec_config_sha256 ?? '').slice(0, 8);
  const want = `ACCEPT ${sha8}`;
  const manual = a.code === 'E_CONFIG_MANAGED_EDITED';
  const canSend = text === want && (!a.includes_onboarding || gateway) && !busy && offline;

  async function send() {
    if (!a) return;
    const sig = `${a.upto_seq}:${a.exec_config_sha256}:${a.managed_exec_sha256}`;
    if (frozen.current?.sig !== sig) frozen.current = { key: newRequestKey(), sig };
    setBusy(true);
    const r = await postConfigAccept({
      ctx: null,
      request_key: frozen.current.key,
      expected: { upto_seq: a.upto_seq, exec_config_sha256: a.exec_config_sha256 ?? '', managed_exec_sha256: a.managed_exec_sha256 },
      manual,
      confirm_text: text,
      gateway_authorized_confirmed: gateway,
    });
    setBusy(false);
    if (!r.ok && r.http === null) {
      setNotice({ tone: 'error', text: acceptErrorText(r) });
      return;
    }
    frozen.current = null;
    if (!r.ok) {
      setNotice({ tone: 'error', text: acceptErrorText(r) });
      await onChanged();
      return;
    }
    setOpen(false);
    setText('');
    setNotice({ tone: 'ok', text: `已接受（${r.value.kind}，水位 seq ${r.value.accepted_upto_seq}）：可在顶栏「启动平台」以新配置启动 qp-exec。` });
    await onChanged();
  }

  return (
    <div className="flex flex-col gap-2" data-testid="accept-panel" data-code={a.code ?? ''}>
      <p className="qp-note-line" role="alert">
        <StatusPill kind="WARN" text="待接受" />
        <span>
          {manual
            ? 'qp.managed.toml 的执行配置在审计之外被修改过：接受前 qp-exec 会拒绝启动。'
            : `有 ${a.pending.length} 条执行配置变更尚未接受（seq ${a.accepted_upto_seq} → ${a.upto_seq}）：接受前 qp-exec 会拒绝启动。`}
        </span>
      </p>
      {a.pending.length > 0 ? (
        <ul className="m-0 pl-5 text-[13px]" data-testid="accept-pending">
          {a.pending.map((c) => (
            <li key={`${c.log}:${c.audit_id}`}>
              <code>{c.seq ? `seq ${c.seq}` : 'legacy'}</code> {changeLine(c)}
            </li>
          ))}
        </ul>
      ) : null}
      {webAccept ? (
        <div className="flex flex-wrap items-center gap-3">
          <Button variant="danger" disabled={!offline} title={offline ? undefined : '须先停机（qp-exec STOPPED_CLEAN）'} onClick={() => setOpen(true)} data-testid="accept-open">
            <UiIcon icon={DoorOpen} size={16} />
            <span>接受执行配置…</span>
          </Button>
          {!offline ? <span className="qp-muted text-[12px]">qp-exec 运行中：先在「运维」停机（排空）到 STOPPED_CLEAN，再接受。</span> : null}
        </div>
      ) : null}
      <CliCommandCard title="在终端接受" command={ACCEPT_CMD} note={webAccept ? '也可在终端完成' : '网页接受未启用（config_management ≠ "web_accept"）'} />
      <Notice tone={notice?.tone ?? 'ok'} text={notice?.text ?? null} />
      <Dialog
        open={open}
        tier="A"
        title="接受执行配置（开门）"
        titleIcon={<UiIcon icon={ShieldCheck} size={18} />}
        description="接受后，下次启动 qp-exec 时以下变更生效；启动仍会做资金上限等强校验。"
        inFlight={busy}
        onClose={() => setOpen(false)}
        testId="accept-dialog"
        footer={
          <>
            <Button onClick={() => setOpen(false)} disabled={busy}>
              取消
            </Button>
            <Button variant="danger" disabled={!canSend} onClick={() => void send()} data-testid="accept-confirm">
              {busy ? '接受中…' : '确认接受'}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-2 text-[13px]">
          <p className="m-0">
            exec_config_sha256 <code title={a.exec_config_sha256 ?? undefined}>{sha12(a.exec_config_sha256)}</code>（已接受{' '}
            <code>{sha12(a.accepted_exec_config_sha256)}</code>）
          </p>
          {manual ? <p className="m-0">包含对 qp.managed.toml 的手工修改（kind MANUAL_EDIT）。</p> : null}
          {a.pending.length > 0 ? <AcceptDiff pending={a.pending} /> : null}
          {a.includes_onboarding ? (
            <label className="qp-ack-box">
              <input type="checkbox" checked={gateway} onChange={(e) => setGateway(e.currentTarget.checked)} data-testid="accept-gateway" />
              <span>已在网关为三个身份（交易、监控、参考行情）授权新托管账户</span>
            </label>
          ) : null}
          <label htmlFor={inputId}>
            逐字输入 <code>{want}</code> 以确认
          </label>
          <Input id={inputId} value={text} autoComplete="off" spellCheck={false} onChange={(e) => setText(e.currentTarget.value)} data-testid="accept-text" />
          {!offline ? <p className="qp-why">qp-exec 未停机：不能接受。</p> : null}
        </div>
      </Dialog>
    </div>
  );
}
