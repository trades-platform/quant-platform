// /settings "数据配置（Tier 2-D）": edit the four web-writable [data] keys through `qp config` (stage -> apply), drop an
// override (恢复基线), discard a staged change, roll back the last write and repair a broken qp.managed.toml. Making a
// change live is a separate, explicit qp-data restart (DataRestartForConfig) — apply never restarts anything.

import { Check, DatabaseZap, Trash2, Undo2, Upload } from 'lucide-react';
import { useId, useRef, useState } from 'react';

import { BootRefusalNotice, useBootRefusal } from '@/components/domain/BootRefusalNotice';
import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { DataBootRefusedBanner, DataRestartForConfig } from '@/components/domain/ConfigDataRestart';
import { StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { Notice, type NoticeTone } from '@/components/ui/Notice';
import { Textarea } from '@/components/ui/Textarea';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink } from '@/hooks/useRealtime';
import {
  configCtx,
  configWriteBlock,
  configWriteErrorText,
  postConfigWrite,
  type ConfigWriteOp,
  type ConfigWriteResult,
} from '@/lib/api';
import { wireJson } from '@/lib/json';
import { newRequestKey } from '@/lib/writes';

import { AcceptPanel, ExecConfigEditor } from './ExecConfigPanel';
import {
  DATA_KEYS,
  dataChange,
  fmtValue,
  valueText,
  type ConfigState,
  type DataKeySpec,
  type StateKey,
} from './settingsApi';

const sha12 = (sha: string | null | undefined) => (sha ? `${sha.slice(0, 12)}…` : '—');

const HINT_TEXT: Readonly<Record<string, string>> = {
  data_restart: '已写入 qp.managed.toml，尚未生效：请执行下方「重启 qp-data 使其生效」。',
  exec_offline: '已写入 qp.managed.toml：qp-exec 未运行，下次启动平台时 qp-data 以新配置启动。',
  data_disabled: '已写入 qp.managed.toml：data.enabled = false，qp-data 未启用，无需重启。',
  exec_accept_restart: '已写入 qp.managed.toml：须先「接受」（见下方执行配置），qp-exec 下次启动时生效。',
};

const OP_DONE: Readonly<Record<ConfigWriteOp, string>> = {
  stage: '已暂存：核对下方差异后点击「应用」写入 qp.managed.toml',
  apply: '已应用',
  discard: '已丢弃暂存变更',
  revert: '已恢复基线（删除覆盖值）',
  rollback: '已回滚到上次写入前的覆盖文件',
};

interface Writer {
  readonly busy: ConfigWriteOp | null;
  readonly notice: { readonly tone: NoticeTone; readonly text: string } | null;
  readonly block: string | null;
  readonly last: ConfigWriteResult | null;
  run(op: ConfigWriteOp, body: Readonly<Record<string, unknown>>): Promise<ConfigWriteResult | null>;
}

/** One write at a time; the request_key is reused only to retry a request whose answer never arrived. */
function useConfigWriter(onChanged: () => Promise<void> | void): Writer {
  const link = useLink();
  const [busy, setBusy] = useState<ConfigWriteOp | null>(null);
  const [notice, setNotice] = useState<Writer['notice']>(null);
  const [last, setLast] = useState<ConfigWriteResult | null>(null);
  const retry = useRef<{ sig: string; key: string } | null>(null);
  const block = configWriteBlock(link.meta, link.writesLocked);
  return {
    busy,
    notice,
    block,
    last,
    async run(op, body) {
      if (busy !== null || block !== null) return null;
      const sig = `${op}:${wireJson(body)}`;
      const key = retry.current?.sig === sig ? retry.current.key : newRequestKey();
      setBusy(op);
      setNotice(null);
      const r = await postConfigWrite(op, { ctx: configCtx(link.meta), request_key: key, ...body });
      setBusy(null);
      retry.current = !r.ok && r.http === null ? { sig, key } : null;
      if (!r.ok) {
        setNotice({ tone: 'error', text: configWriteErrorText(r) });
        if (r.http !== null) await onChanged();
        return null;
      }
      setLast(r.value);
      const hint = r.value.restart_hint ? HINT_TEXT[r.value.restart_hint] : null;
      setNotice({ tone: 'ok', text: `${OP_DONE[op]}${r.value.idempotent ? '（重放，未重复写入）' : ''}${hint ? ` · ${hint}` : ''}` });
      await onChanged();
      return r.value;
    },
  };
}

function expected(st: ConfigState): { base_sha256: string; managed_sha256: string } {
  return { base_sha256: st.base_sha256, managed_sha256: st.managed_sha256 };
}

function V({ v }: { v: unknown }) {
  if (Array.isArray(v) && v.length > 0) {
    return (
      <span className="qp-value-list">
        {v.map((x, i) => (
          <code key={i} className="qp-value-chip">
            {fmtValue(x)}
          </code>
        ))}
      </span>
    );
  }
  const text = fmtValue(v);
  return text === '—' ? <span className="qp-kv-null">—</span> : <code className="tabular-nums break-all">{text}</code>;
}

function DiffTable({ rows, testId }: { rows: readonly { key: string; before: unknown; after: unknown }[]; testId: string }) {
  return (
    <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="变更差异" data-testid={testId}>
      <table className="qp-table">
        <thead>
          <tr>
            <th>键</th>
            <th>当前生效</th>
            <th>变更后</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((d) => (
            <tr key={d.key} data-key={d.key}>
              <td>
                <code>{d.key}</code>
              </td>
              <td>
                <V v={d.before} />
              </td>
              <td>
                <V v={d.after} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ManagedErrors({ st, w }: { st: ConfigState; w: Writer }) {
  const errors = st.managed_errors ?? [];
  if (errors.length === 0) return null;
  return (
    <div className="flex flex-col gap-2" role="alert" data-testid="managed-errors">
      <p className="qp-note-line">
        <StatusPill kind="DANGER" text="覆盖文件无效" />
        <span>
          qp.managed.toml 无法合并，qp-exec / qp-data 会拒绝启动；请撤销出错的覆盖或回滚。
        </span>
      </p>
      <ul className="m-0 flex flex-col gap-1 pl-0">
        {errors.map((e) => (
          <li key={`${e.code}:${e.key ?? ''}`} className="flex flex-wrap items-center gap-2" data-error-key={e.key ?? ''}>
            <code>{e.code}</code>
            <span className="text-[13px]">{e.message}</span>
            {e.revertable && e.key !== null ? (
              <Button
                size="sm"
                variant="danger-outline"
                disabled={w.busy !== null || w.block !== null}
                onClick={() => void w.run('revert', { expected: expected(st), key: e.key })}
                data-testid={`managed-error-revert-${e.key}`}
              >
                <UiIcon icon={Trash2} size={14} />
                <span>撤销该覆盖</span>
              </Button>
            ) : null}
          </li>
        ))}
      </ul>
      <CliCommandCard
        title="终端修复"
        command={['qp config state --config <qp.toml> --json', 'qp config revert <key> --config <qp.toml>', 'qp config rollback --scope data --config <qp.toml>'].join('\n')}
      />
    </div>
  );
}

function Pending({ st, w }: { st: ConfigState; w: Writer }) {
  const p = st.pending;
  if (!p) return null;
  const stale = p.base_sha256 !== st.base_sha256 || p.managed_sha256 !== st.managed_sha256;
  return (
    <div className="flex flex-col gap-2" data-testid="config-pending">
      <p className="qp-note-line">
        <StatusPill kind="WARN" text="待应用" />
        <span>
          暂存 {p.audit_id}（seq {p.seq}，{p.os_user}），尚未写入 qp.managed.toml
          {stale ? '；配置文件已变化，此暂存已过期，请丢弃后重新暂存' : ''}
        </span>
      </p>
      <DiffTable rows={p.diff} testId="config-pending-diff" />
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="primary"
          disabled={stale || w.busy !== null || w.block !== null}
          aria-busy={w.busy === 'apply'}
          onClick={() => void w.run('apply', { expected: expected(st), scope: p.scope })}
          data-testid="config-apply"
        >
          <UiIcon icon={Upload} size={16} />
          <span>{w.busy === 'apply' ? '应用中…' : '应用（写入 qp.managed.toml）'}</span>
        </Button>
        <Button
          disabled={w.busy !== null || w.block !== null}
          onClick={() => void w.run('discard', { expected: { stage_audit_id: p.audit_id } })}
          data-testid="config-discard"
        >
          <UiIcon icon={Trash2} size={14} />
          <span>丢弃</span>
        </Button>
        <span className="qp-muted text-[12px]">
          预计 data_config_sha256 <code>{sha12(p.preview_data_config_sha256)}</code>
        </span>
      </div>
    </div>
  );
}

function RunningCell({ st, row }: { st: ConfigState; row: StateKey | undefined }) {
  const running = st.running?.data_config_sha256 ?? null;
  if (running === null) return <span className="qp-kv-null">—</span>;
  if (running === st.data_config_sha256) return <V v={row?.effective_value} />;
  return <span className="qp-muted text-[12px]">旧配置（待重启）</span>;
}

function Editor({ st, w }: { st: ConfigState; w: Writer }) {
  const idBase = useId();
  const rows = new Map(st.keys.map((k) => [k.key, k]));
  const initial = () => Object.fromEntries(DATA_KEYS.map((s) => [s.key, valueText(s, rows.get(s.key)?.effective_value)]));
  const [form, setForm] = useState<Record<string, string>>(initial);
  const [problem, setProblem] = useState<string | null>(null);
  const [confirmRevert, setConfirmRevert] = useState<string | null>(null);
  const merged = st.merged !== false;
  const locked = !merged ? '覆盖文件无效：先修复（见上方）' : st.pending ? '已有待应用的暂存变更：先应用或丢弃' : w.block;

  function stage() {
    const changes = [];
    for (const spec of DATA_KEYS) {
      const row = rows.get(spec.key);
      if (!row?.web_writable) continue;
      const c = dataChange(spec, form[spec.key] ?? '', row.effective_value);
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
    void w.run('stage', { expected: expected(st), changes });
  }

  return (
    <div className="flex flex-col gap-3" data-testid="data-config-editor">
      <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="Tier 2-D 数据配置">
        <table className="qp-table qp-table-wrapcells table-fixed w-full min-w-[960px]">
          <colgroup>
            <col className="w-[18%]" />
            <col className="w-[14%]" />
            <col className="w-[14%]" />
            <col className="w-[14%]" />
            <col className="w-[14%]" />
            <col className="w-[16%]" />
            <col className="w-[10%]" />
          </colgroup>
          <thead>
            <tr>
              <th>键</th>
              <th>
                基线 <code className="qp-th-file">qp.toml</code>
              </th>
              <th>
                覆盖 <code className="qp-th-file">qp.managed.toml</code>
              </th>
              <th>生效</th>
              <th>运行中</th>
              <th>新值</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {DATA_KEYS.map((spec: DataKeySpec) => {
              const row = rows.get(spec.key);
              const writable = row?.web_writable === true;
              const id = `${idBase}-${spec.key}`;
              const overridden = row?.managed_value !== null && row?.managed_value !== undefined;
              return (
                <tr key={spec.key} data-key={spec.key} data-writable={writable ? 'true' : 'false'}>
                  <td>
                    <label htmlFor={id} className="flex flex-col gap-0.5">
                      <span>{spec.label}</span>
                      <code className="qp-muted text-[11px]">{spec.key}</code>
                      {row?.inactive ? <span className="qp-muted text-[11px]">未生效：{row.inactive_reason}</span> : null}
                    </label>
                  </td>
                  <td>
                    <V v={row?.base_value} />
                  </td>
                  <td>
                    <V v={row?.managed_value} />
                    {row?.managed_status === 'inactive' ? <span className="qp-muted text-[11px]"> 未生效覆盖</span> : null}
                  </td>
                  <td>
                    <V v={row?.effective_value} />
                  </td>
                  <td>
                    <RunningCell st={st} row={row} />
                  </td>
                  <td>
                    {spec.kind === 'symbols' ? (
                      <Textarea
                        id={id}
                        rows={3}
                        spellCheck={false}
                        className="font-mono"
                        disabled={!writable || locked !== null}
                        value={form[spec.key] ?? ''}
                        onChange={(e) => setForm((f) => ({ ...f, [spec.key]: e.currentTarget.value }))}
                        data-testid={`data-input-${spec.key}`}
                      />
                    ) : (
                      <Input
                        id={id}
                        inputMode="numeric"
                        className="tabular-nums"
                        disabled={!writable || locked !== null}
                        value={form[spec.key] ?? ''}
                        placeholder={`${spec.min}–${spec.max}${spec.unit ? ` ${spec.unit}` : ''}`}
                        onChange={(e) => setForm((f) => ({ ...f, [spec.key]: e.currentTarget.value.trim() }))}
                        data-testid={`data-input-${spec.key}`}
                      />
                    )}
                  </td>
                  <td>
                    {overridden ? (
                      confirmRevert === spec.key ? (
                        <span className="inline-flex flex-wrap gap-1">
                          <Button
                            size="sm"
                            variant="danger-outline"
                            disabled={w.busy !== null || (w.block !== null) || Boolean(st.pending)}
                            onClick={() => {
                              setConfirmRevert(null);
                              void w.run('revert', { expected: expected(st), key: spec.key });
                            }}
                            data-testid={`data-revert-confirm-${spec.key}`}
                          >
                            <UiIcon icon={Check} size={14} />
                            <span>确认</span>
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => setConfirmRevert(null)}>
                            取消
                          </Button>
                        </span>
                      ) : (
                        <Button
                          size="sm"
                          variant="ghost"
                          title="删除覆盖值，回到 qp.toml 基线（需重启 qp-data 生效）"
                          disabled={w.busy !== null || Boolean(st.pending)}
                          onClick={() => setConfirmRevert(spec.key)}
                          data-testid={`data-revert-${spec.key}`}
                        >
                          <UiIcon icon={Undo2} size={14} />
                          <span>恢复基线</span>
                        </Button>
                      )
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {problem ? (
        <p className="qp-field-err" role="alert" data-testid="data-config-problem">
          {problem}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="primary"
          disabled={locked !== null || w.busy !== null}
          title={locked ?? undefined}
          aria-busy={w.busy === 'stage'}
          onClick={stage}
          data-testid="config-stage"
        >
          <UiIcon icon={DatabaseZap} size={16} />
          <span>{w.busy === 'stage' ? '校验中…' : '暂存变更'}</span>
        </Button>
        {locked ? <span className="qp-muted text-[12px]">{locked}</span> : null}
      </div>
    </div>
  );
}

function Rollback({ st, w, scope = 'data' }: { st: ConfigState; w: Writer; scope?: 'data' | 'exec' }) {
  const rb = scope === 'data' ? st.rollback : st.rollback_exec;
  const [confirm, setConfirm] = useState(false);
  if (!rb) return null;
  const tid = scope === 'data' ? 'config-rollback' : 'config-rollback-exec';
  return (
    <div className="flex flex-wrap items-center gap-3" data-testid={tid}>
      <span className="qp-note-line">
        可回滚：{rb.action === 'APPLY' ? '上次应用' : `上次恢复基线 ${rb.key ?? ''}`}（{rb.audit_id}）
        {rb.changes && rb.changes.length > 0 ? ` · 涉及 ${rb.changes.map((c) => c.key).join('、')}` : ''}
      </span>
      {confirm ? (
        <>
          <Button
            size="sm"
            variant="danger"
            disabled={w.busy !== null || w.block !== null || Boolean(st.pending)}
            onClick={() => {
              setConfirm(false);
              void w.run('rollback', { expected: expected(st), scope });
            }}
            data-testid={`${tid}-confirm`}
          >
            <UiIcon icon={Undo2} size={14} />
            <span>确认回滚</span>
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setConfirm(false)}>
            取消
          </Button>
        </>
      ) : (
        <Button size="sm" disabled={w.busy !== null || Boolean(st.pending)} onClick={() => setConfirm(true)} data-testid={`${tid}-open`}>
          <UiIcon icon={Undo2} size={14} />
          <span>回滚上次写入…</span>
        </Button>
      )}
    </div>
  );
}

function InactiveOverrides({ st, w }: { st: ConfigState; w: Writer }) {
  const items = (st.managed_entries ?? []).filter((e) => e.status === 'inactive');
  if (items.length === 0) return null;
  return (
    <div className="flex flex-col gap-1" data-testid="inactive-overrides">
      <p className="qp-note-line">未生效覆盖（当前数据源 / 环境下不适用，保留但不合并）：</p>
      {items.map((e) => (
        <span key={e.key} className="flex flex-wrap items-center gap-2">
          <code>{e.key}</code> = <V v={e.value} />
          <Button
            size="sm"
            variant="ghost"
            disabled={w.busy !== null || w.block !== null || Boolean(st.pending)}
            onClick={() => void w.run('revert', { expected: expected(st), key: e.key })}
            data-testid={`inactive-revert-${e.key}`}
          >
            <UiIcon icon={Trash2} size={14} />
            <span>清除</span>
          </Button>
        </span>
      ))}
    </div>
  );
}

export function ManagedConfigPanel({ st, onChanged }: { st: ConfigState; onChanged: () => Promise<void> | void }) {
  const w = useConfigWriter(onChanged);
  const refusal = useBootRefusal(true);
  const run = st.running;
  const needsRestart = Boolean(run?.data_pending_restart) || w.last?.restart_hint === 'data_restart';
  return (
    <SubSection testId="managed-config" icon={DatabaseZap} title="网页可改配置（qp.managed.toml · Tier 2-D / 2-X）" stale={false}>
      <div className="flex flex-col gap-4">
        <DataBootRefusedBanner onRolledBack={() => void onChanged()} />
        <ManagedErrors st={st} w={w} />
        <Pending st={st} w={w} />
        {/* Remounted (form reloaded) whenever the disk config changes: after a write or someone else's change. */}
        <Editor key={`${st.base_sha256}:${st.managed_sha256}`} st={st} w={w} />
        <InactiveOverrides st={st} w={w} />
        <Rollback st={st} w={w} />
        <Notice tone={w.notice?.tone ?? 'ok'} text={w.notice?.text ?? null} />
        <BootRefusalNotice refusal={refusal} settingsLink={false} />
        <h3 className="qp-section-title">执行配置（Tier 2-X）· 接受后重启 qp-exec 生效</h3>
        <ExecConfigEditor key={`x:${st.base_sha256}:${st.managed_sha256}`} st={st} w={w} />
        <Rollback st={st} w={w} scope="exec" />
        <AcceptPanel st={st} onChanged={onChanged} />
        {st.data_enabled === false ? (
          <p className="qp-note-line">data.enabled = false：qp-data 未启用，写入的配置在启用后生效。</p>
        ) : needsRestart && st.merged !== false ? (
          <div className="flex flex-col gap-2" data-testid="config-restart-step">
            <h3 className="qp-section-title">第 2 步 · 重启 qp-data 使其生效</h3>
            <DataRestartForConfig targetSha={st.data_config_sha256} />
          </div>
        ) : null}
      </div>
    </SubSection>
  );
}
