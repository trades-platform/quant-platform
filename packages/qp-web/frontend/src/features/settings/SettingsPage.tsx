import { ExternalLink, FileCog, Lock, RefreshCw, Save, SlidersHorizontal, SquareTerminal } from 'lucide-react';
import { Fragment, useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react';

import { CliCommandCard } from '@/components/domain/CliCommandCard';
import { KeyValueList, type KvRow } from '@/components/domain/KeyValueList';
import { PageMasthead } from '@/components/domain/PageMasthead';
import { StatusPill } from '@/components/domain/StatusPill';
import { SubSection } from '@/components/domain/SubSection';
import { Badge, type BadgeTone } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { Notice, type NoticeTone } from '@/components/ui/Notice';
import { Textarea } from '@/components/ui/Textarea';
import { UiIcon } from '@/components/ui/UiIcon';
import { BAR_PERIODS, BARS_COUNT_MAX, DATA_ADJUST_MODES } from '@/lib/api';

import {
  EXPLORER_SYMBOLS_MAX,
  fetchOverview,
  fetchWebSettings,
  fmtValue,
  formToSettings,
  gatewayUrlProblem,
  groupOverview,
  LOCK_TEXT,
  NOT_ENFORCED_TEXT,
  saveWebSettings,
  TIER_TEXT,
  toForm,
  type ConfigSchema,
  type DegradedState,
  type Failure,
  type Overview,
  type OverviewRow,
  type Reply,
  type SettingsForm,
  type WebSettingsDoc,
} from './settingsApi';
import { ManagedConfigPanel } from './ManagedConfigPanel';

const SETTINGS_ERROR: Readonly<Record<string, string>> = {
  E_SETTINGS_UNCONFIGURED: 'qp-web 启动时未指定 --qp-home，网页设置不可用（由 qp up 拉起时会自动指定）',
  E_CONFLICT: '设置已被其他页面修改：已载入最新值，请核对后重新保存',
  E_INVALID_PARAMS: '字段不合规，已拒绝保存',
  E_INVALID_BODY: '请求格式不正确',
  E_SETTINGS_WRITE: '写入设置文件失败',
  E_NETWORK: '无法连接 qp-web',
};

const OVERVIEW_ERROR: Readonly<Record<string, string>> = {
  E_TOOL_FAILED: '`qp config` 执行失败（qp.toml 可能有误，见 qp-web 日志）',
  E_TOOL_OUTPUT: '`qp config` 的输出无法识别',
  E_TOOL_TIMEOUT: '`qp config` 超时',
  E_SPAWN_FAILED: '无法启动 `qp config`',
  E_NETWORK: '无法连接 qp-web',
};

const ENABLE_OVERVIEW_CMD = [
  '# edit <qp.toml>: [web] config_management = "terminal_accept"',
  'qp down --web-only --config <qp.toml>',
  'qp up --web-only --config <qp.toml>',
].join('\n');

const FIELD_LABEL: Readonly<Record<keyof SettingsForm, string>> = {
  gateway_url: 'Gateway 工作台链接',
  bars_default_count: '默认条数',
  bars_default_period: '默认周期',
  bars_default_adjust: '默认复权',
  explorer_symbols: '常用标的',
};

const sha12 = (sha: string | null | undefined) => (sha ? `${sha.slice(0, 12)}…` : '—');

function fieldOf(serverField: string | null): keyof SettingsForm | null {
  const name = serverField?.replace(/^settings\./, '').replace(/\[\d+\]$/, '');
  return name && name in FIELD_LABEL ? (name as keyof SettingsForm) : null;
}

/** Plain link that only ever opens http(s) targets in a new, unrelated browsing context. */
export function SafeLink({ url, testId }: { url: string | null; testId?: string }) {
  if (!url || gatewayUrlProblem(url) !== null) return <span className="qp-muted">—</span>;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer" className="qp-l0-link" data-testid={testId}>
      <span className="font-mono">{url}</span>
      <UiIcon icon={ExternalLink} size={14} />
    </a>
  );
}

// ------------------------------------------------------------------------------------------- Tier 1 settings

export function WebSettingsPanel() {
  const ids = { url: useId(), count: useId(), period: useId(), adjust: useId(), symbols: useId() };
  const [doc, setDoc] = useState<Reply<WebSettingsDoc> | null>(null);
  const [form, setForm] = useState<SettingsForm | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<{ text: string; field: keyof SettingsForm | null } | null>(null);
  const [notice, setNotice] = useState<{ tone: NoticeTone; text: string } | null>(null);

  const load = useCallback(async () => {
    const r = await fetchWebSettings();
    setDoc(r);
    if (r.ok) setForm(toForm(r.value.settings));
    return r;
  }, []);

  useEffect(() => {
    let alive = true;
    void fetchWebSettings().then((r) => {
      if (!alive) return;
      setDoc(r);
      if (r.ok) setForm(toForm(r.value.settings));
    });
    return () => {
      alive = false;
    };
  }, []);

  const current = doc?.ok ? doc.value : null;

  async function onSubmit(ev: FormEvent<HTMLFormElement>) {
    ev.preventDefault();
    if (!current || !form || busy) return;
    const built = formToSettings(form);
    if ('problem' in built) {
      setProblem({ text: built.problem, field: built.field });
      setNotice(null);
      return;
    }
    setProblem(null);
    setBusy(true);
    const r = await saveWebSettings(current.etag, built.settings);
    setBusy(false);
    if (r.ok) {
      setDoc(r);
      setForm(toForm(r.value.settings));
      setNotice({ tone: 'ok', text: '已保存 · 立即生效（顶栏 L0 Gateway 链接与 Bar 查询默认值）' });
      return;
    }
    const failed: Failure = r;
    const field = fieldOf(failed.field);
    if (failed.code === 'E_CONFLICT') await load();
    const base = SETTINGS_ERROR[failed.code] ?? `保存失败 · ${failed.code}`;
    setNotice({ tone: 'error', text: field ? `${base}：${FIELD_LABEL[field]}` : base });
    if (field) setProblem({ text: base, field });
  }

  const set = (k: keyof SettingsForm) => (v: string) => setForm((f) => (f ? { ...f, [k]: v } : f));
  const invalid = (k: keyof SettingsForm) => (problem?.field === k ? true : undefined);

  return (
    <SubSection testId="web-settings" icon={SlidersHorizontal} title="qp-web 设置（Tier 1 · 即时生效）" stale={false}>
      {doc === null ? <p className="qp-empty-line">正在读取 qp-web 设置…</p> : null}
      {doc !== null && !doc.ok ? (
        <p className="qp-note-line" role="alert" data-testid="web-settings-unavailable">
          <StatusPill kind={doc.code === 'E_SETTINGS_UNCONFIGURED' ? 'DISABLED' : 'UNOBSERVED'} text={doc.code} />
          <span>{SETTINGS_ERROR[doc.code] ?? '设置暂不可用'}</span>
        </p>
      ) : null}
      {current && form ? (
        <form className="flex flex-col gap-4" onSubmit={(e) => void onSubmit(e)} noValidate data-testid="web-settings-form">
          <p className="qp-note-line">
            保存在 &lt;qp_home&gt;/web/settings.json（每次保存追加审计 settings_audit.jsonl）；主题、密度与列偏好仍只存于本浏览器。
            {current.load_error ? <span> 设置文件无法读取（{current.load_error}），当前显示默认值。</span> : null}
          </p>
          <div className="flex flex-wrap items-start gap-4">
            <div className="qp-field qp-field-wide">
              <label htmlFor={ids.url} className="qp-label">
                {FIELD_LABEL.gateway_url}（留空则使用启动参数）
              </label>
              <Input
                id={ids.url}
                value={form.gateway_url}
                placeholder={current.fallback.gateway_url ?? 'http://127.0.0.1:8799/'}
                autoComplete="off"
                spellCheck={false}
                maxLength={512}
                aria-invalid={invalid('gateway_url')}
                onChange={(e) => set('gateway_url')(e.currentTarget.value)}
                data-testid="setting-gateway-url"
              />
              <span className="qp-note-line">
                当前生效：
                <SafeLink url={current.settings.gateway_url ?? current.fallback.gateway_url} testId="gateway-link" />
              </span>
            </div>
          </div>
          <div className="flex flex-wrap items-start gap-4">
            <div className="qp-field">
              <label htmlFor={ids.count} className="qp-label">
                {FIELD_LABEL.bars_default_count}（1–{BARS_COUNT_MAX}）
              </label>
              <Input
                id={ids.count}
                inputMode="numeric"
                className="tabular-nums"
                value={form.bars_default_count}
                placeholder="100"
                aria-invalid={invalid('bars_default_count')}
                onChange={(e) => set('bars_default_count')(e.currentTarget.value.trim())}
                data-testid="setting-bars-count"
              />
            </div>
            <div className="qp-field">
              <label htmlFor={ids.period} className="qp-label">
                {FIELD_LABEL.bars_default_period}
              </label>
              <NativeSelect id={ids.period} value={form.bars_default_period} onChange={(e) => set('bars_default_period')(e.currentTarget.value)} data-testid="setting-bars-period">
                <option value="">（未设置 · 5m）</option>
                {BAR_PERIODS.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </NativeSelect>
            </div>
            <div className="qp-field">
              <label htmlFor={ids.adjust} className="qp-label">
                {FIELD_LABEL.bars_default_adjust}
              </label>
              <NativeSelect id={ids.adjust} value={form.bars_default_adjust} onChange={(e) => set('bars_default_adjust')(e.currentTarget.value)} data-testid="setting-bars-adjust">
                <option value="">（未设置 · NONE）</option>
                {DATA_ADJUST_MODES.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </NativeSelect>
            </div>
          </div>
          <div className="qp-field qp-field-wide">
            <label htmlFor={ids.symbols} className="qp-label">
              {FIELD_LABEL.explorer_symbols}（Bar 查询候选，最多 {EXPLORER_SYMBOLS_MAX} 个，逗号或换行分隔）
            </label>
            <Textarea
              id={ids.symbols}
              rows={3}
              spellCheck={false}
              className="font-mono"
              value={form.explorer_symbols}
              placeholder="600519.SH"
              aria-invalid={invalid('explorer_symbols')}
              onChange={(e) => set('explorer_symbols')(e.currentTarget.value)}
              data-testid="setting-symbols"
            />
          </div>
          {problem ? (
            <p className="qp-field-err" role="alert" data-testid="web-settings-problem">
              {problem.text}
            </p>
          ) : null}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" disabled={busy} aria-busy={busy} data-testid="web-settings-save">
              <UiIcon icon={Save} size={16} />
              <span>{busy ? '保存中…' : '保存'}</span>
            </Button>
            <span className="qp-muted font-mono text-[12px]" title={current.etag}>
              etag {sha12(current.etag)}
            </span>
            <Notice tone={notice?.tone ?? 'ok'} text={notice?.text ?? null} />
          </div>
        </form>
      ) : null}
    </SubSection>
  );
}

// ------------------------------------------------------------------------------------------- config overview

const TIER_TONE: Readonly<Record<string, BadgeTone>> = { '1': 'ok', '2-D': 'neutral', '2-X': 'warn', '3': 'unknown' };

function TierBadge({ tier }: { tier: string }) {
  return (
    <Badge tone={TIER_TONE[tier] ?? 'neutral'} title={TIER_TEXT[tier] ?? tier}>
      {tier === '3' ? <UiIcon icon={Lock} size={14} /> : null}
      <span>T{tier}</span>
    </Badge>
  );
}

function NotEnforcedBadge() {
  return (
    <span data-testid="not-enforced">
      <Badge tone="warn" title="Not enforced by qp-exec：仅用于展示或视图截断，业务范围由柜台权限与策略 BookConfig 约束">
        {NOT_ENFORCED_TEXT}
      </Badge>
    </span>
  );
}

function Value({ v }: { v: unknown }) {
  const text = fmtValue(v);
  return text === '—' ? <span className="qp-kv-null">—</span> : <code className="tabular-nums break-all">{text}</code>;
}

function ConfigRow({ row, open, onToggle }: { row: OverviewRow; open: boolean; onToggle: () => void }) {
  const { state: s, def } = row;
  const label = s.index !== null ? `${s.index} · ${def?.name ?? s.key}` : (def?.name ?? s.key);
  const lock = s.tier === '3' ? (def?.lock ?? def?.lock_otherwise ?? null) : null;
  return (
    <Fragment>
      <tr data-key={s.key} data-tier={s.tier} data-inactive={s.inactive ? 'true' : 'false'} className={s.inactive ? 'qp-muted' : undefined}>
        <td>
          <div className="flex flex-wrap items-center gap-1.5">
            {lock ? (
              <span title={LOCK_TEXT[lock.code] ?? lock.reason} aria-label="只读（终端修改）" data-testid="tier3-lock">
                <UiIcon icon={Lock} size={14} />
              </span>
            ) : null}
            <code title={s.key}>{label}</code>
            {def?.not_enforced_by_exec ? <NotEnforcedBadge /> : null}
            {def?.secret_ref ? <Badge tone="neutral" title="只显示秘钥引用名，从不读取秘钥值">秘钥引用</Badge> : null}
            {s.redacted ? <Badge tone="neutral" title="外发 URL 可能内嵌凭据：只显示协议与主机">已脱敏</Badge> : null}
            {s.inactive ? <Badge tone="stale" title={s.inactive_reason ?? '条件未满足'}>未生效</Badge> : null}
          </div>
        </td>
        <td>
          <Value v={s.base_value} />
          {s.explicit ? null : <span className="qp-muted text-[11px]"> 默认</span>}
        </td>
        <td>
          <Value v={s.managed_value} />
        </td>
        <td>
          <Value v={s.effective_value} />
        </td>
        <td>
          <Value v={s.running_value} />
        </td>
        <td>
          <TierBadge tier={s.tier} />
        </td>
        <td>{s.scope}</td>
        <td>
          {def ? (
            <Button size="sm" variant="ghost" aria-expanded={open} onClick={onToggle} title="在哪里改">
              <UiIcon icon={SquareTerminal} size={14} />
              <span>{open ? '收起' : '在哪里改'}</span>
            </Button>
          ) : null}
        </td>
      </tr>
      {open && def ? (
        <tr>
          <td colSpan={8}>
            {lock ? <p className="qp-note-line">锁定原因：{LOCK_TEXT[lock.code] ?? lock.reason}</p> : null}
            {s.tier !== '3' ? <p className="qp-note-line">{TIER_TEXT[s.tier]}{s.tier === '2-X' ? '；目前请在终端修改。' : ''}</p> : null}
            {def.note ? <p className="qp-note-line">{def.note}</p> : null}
            <CliCommandCard title={`修改 ${s.key}`} command={def.cli_command} />
          </td>
        </tr>
      ) : null}
    </Fragment>
  );
}

function FullOverview({ ov, onChanged }: { ov: Extract<Overview, { kind: 'full' }>; onChanged: () => Promise<void> }) {
  const [openKey, setOpenKey] = useState<string | null>(null);
  const st = ov.state;
  const run = st.running;
  const kv: KvRow[] = [
    ['config_management', <code key="cm">{st.config_management}</code>],
    ['env · execution_group', <code key="env">{`${st.env} · ${st.execution_group}`}</code>],
    ['data.source', <code key="src">{st.data_source}</code>],
    ['base_sha256（qp.toml）', <code key="b" title={st.base_sha256}>{sha12(st.base_sha256)}</code>],
    ['managed_sha256（qp.managed.toml）', <code key="m" title={st.managed_sha256}>{sha12(st.managed_sha256)}</code>],
    ['exec_config_sha256', <code key="e" title={st.exec_config_sha256}>{sha12(st.exec_config_sha256)}</code>],
    ['managed_exec_sha256', <code key="me" title={st.managed_exec_sha256}>{sha12(st.managed_exec_sha256)}</code>],
    ['data_config_sha256', <code key="d" title={st.data_config_sha256 ?? undefined}>{sha12(st.data_config_sha256)}</code>],
    ['运行中 qp-exec 配置', run?.config_sha256 ? <code key="r" title={run.config_sha256}>{sha12(run.config_sha256)}</code> : null],
  ];
  return (
    <div className="flex flex-col gap-4" data-testid="config-overview-full">
      {st.config_management !== 'off' ? <ManagedConfigPanel st={st} onChanged={onChanged} /> : null}
      <KeyValueList rows={kv} testId="config-fingerprints" />
      {run?.pending_restart ? (
        <p className="qp-note-line" data-testid="config-pending-restart">
          <StatusPill kind="WARN" text="待重启" />
          <span>磁盘上的 qp.toml 与运行中的 qp-exec 不一致：重启 qp-exec 后生效。</span>
        </p>
      ) : null}
      {st.managed_file.present ? (
        <p className="qp-note-line" data-testid="managed-file-status">
          {st.merged === false ? (
            <>
              <StatusPill kind="DANGER" text="qp.managed.toml 无效" />
              <span>覆盖文件无法合并，生效值暂按 qp.toml 显示；请在上方「数据配置」修复。</span>
            </>
          ) : (
            <>
              <StatusPill kind="OK" text="qp.managed.toml 已合并" />
              <span>生效值 = qp.toml 基线 + 覆盖值（白名单键）。</span>
            </>
          )}
        </p>
      ) : null}
      {st.warnings.map((w) => (
        <p key={w} className="qp-note-line">
          <StatusPill kind="WARN" text="配置告警" />
          <span>{w}</span>
        </p>
      ))}
      {groupOverview(ov.schema, st).map((g) => (
        <section key={g.section.path} aria-label={g.section.header} data-section={g.section.path}>
          <h3 className="qp-section-title">
            <code>{g.section.header}</code>
            {g.section.active_when ? (
              <span className="qp-muted text-[12px]">
                仅当 {Object.entries(g.section.active_when).map(([k, v]) => `${k} = "${v}"`).join('，')} 时生效
              </span>
            ) : null}
          </h3>
          {g.rows.length === 0 ? (
            <p className="qp-empty-line">（无条目）</p>
          ) : (
            <div className="qp-table-wrap" tabIndex={0} role="region" aria-label={`${g.section.header} 配置项`}>
              <table className="qp-table table-fixed w-full min-w-[960px]">
                <colgroup>
                  <col className="w-[24%]" />
                  <col className="w-[18%]" />
                  <col className="w-[6%]" />
                  <col className="w-[18%]" />
                  <col className="w-[12%]" />
                  <col className="w-[7%]" />
                  <col className="w-[6%]" />
                  <col className="w-[9%]" />
                </colgroup>
                <thead>
                  <tr>
                    <th>键</th>
                    <th>基线值（qp.toml）</th>
                    <th>覆盖值</th>
                    <th>生效值</th>
                    <th>运行值</th>
                    <th>Tier</th>
                    <th>作用域</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {g.rows.map((row) => (
                    <ConfigRow
                      key={row.state.key}
                      row={row}
                      open={openKey === row.state.key}
                      onToggle={() => setOpenKey((k) => (k === row.state.key ? null : row.state.key))}
                    />
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ))}
    </div>
  );
}

function DegradedOverview({ d }: { d: DegradedState }) {
  const pc = d.platform_config;
  const kv: KvRow[] = [
    ['env · execution_group', <code key="env">{`${d.env} · ${d.execution_group}`}</code>],
    ['qp-exec 状态', <code key="s">{d.exec_state}</code>],
    ['Gateway 工作台', <SafeLink key="g" url={d.gateway_url} />],
    ['账户托管工具', d.account_onboarding ? '已启用' : '未启用'],
    ['运行中 qp-exec 配置', pc ? <code key="c" title={pc.config_sha256}>{sha12(pc.config_sha256)}</code> : null],
    ['exec.enabled_algos', pc ? <code key="a">{pc.enabled_algos.join(', ')}</code> : null],
    [
      'exec.max_strategies',
      pc ? (
        <span key="m" className="inline-flex items-center gap-1.5">
          <code className="tabular-nums">{pc.max_strategies}</code>
          <NotEnforcedBadge />
        </span>
      ) : null,
    ],
    ['运行中 qp-data 配置', d.data_config_sha256 ? <code key="d">{sha12(d.data_config_sha256)}</code> : null],
  ];
  return (
    <div className="flex flex-col gap-4" data-testid="config-overview-degraded">
      <p className="qp-note-line">
        <StatusPill kind="DISABLED" text="config_management = off" />
        <span>未启用配置总览：只显示运行中的 qp-exec 能报告的信息。在终端开启后可查看全部配置键与修改指引。</span>
      </p>
      <CliCommandCard title="开启平台配置总览" command={ENABLE_OVERVIEW_CMD} note="只能在终端开启" />
      <KeyValueList rows={kv} testId="config-degraded-kv" />
      {pc && pc.accounts.length > 0 ? (
        <div className="qp-table-wrap" tabIndex={0} role="region" aria-label="运行中的账户配置">
          <table className="qp-table">
            <thead>
              <tr>
                <th>账户</th>
                <th>类型</th>
                <th>主体</th>
                <th className="is-num">capital_cap_e4</th>
                <th>enabled_biz</th>
              </tr>
            </thead>
            <tbody>
              {pc.accounts.map((a) => (
                <tr key={a.account_id}>
                  <td className="font-mono">{a.account_id}</td>
                  <td>{a.account_type}</td>
                  <td className="font-mono">{a.entity_id}</td>
                  <td className="is-num">{a.capital_cap_e4}</td>
                  <td>
                    <span className="inline-flex items-center gap-1.5">
                      <code>{a.enabled_biz.join(', ')}</code>
                      <NotEnforcedBadge />
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  );
}

export function ConfigOverview() {
  const [reply, setReply] = useState<Reply<Overview> | null>(null);
  const [loading, setLoading] = useState(false);
  const schemaRef = useRef<ConfigSchema | null>(null);

  const keep = (r: Reply<Overview>) => {
    if (r.ok && r.value.kind === 'full') schemaRef.current = r.value.schema;
    setReply(r);
  };

  const refresh = useCallback(async () => {
    setLoading(true);
    const r = await fetchOverview(schemaRef.current);
    if (r.ok && r.value.kind === 'full') schemaRef.current = r.value.schema;
    setReply(r);
    setLoading(false);
  }, []);

  useEffect(() => {
    let alive = true;
    void fetchOverview(null).then((r) => {
      if (alive) keep(r);
    });
    return () => {
      alive = false;
    };
  }, []);

  return (
    <SubSection
      testId="config-overview"
      icon={FileCog}
      title="平台配置总览"
      stale={false}
      actions={
        <Button size="sm" onClick={() => void refresh()} disabled={loading} aria-busy={loading} data-testid="config-refresh">
          <UiIcon icon={RefreshCw} size={14} />
          <span>刷新</span>
        </Button>
      }
    >
      {reply === null ? <p className="qp-empty-line">正在读取平台配置…</p> : null}
      {reply !== null && !reply.ok ? (
        <p className="qp-note-line" role="alert" data-testid="config-overview-error">
          <StatusPill kind="UNOBSERVED" text={reply.code} />
          <span>{OVERVIEW_ERROR[reply.code] ?? '平台配置暂不可用'}</span>
        </p>
      ) : null}
      {reply?.ok && reply.value.kind === 'full' ? <FullOverview ov={reply.value} onChanged={refresh} /> : null}
      {reply?.ok && reply.value.kind === 'degraded' ? <DegradedOverview d={reply.value.degraded} /> : null}
    </SubSection>
  );
}

export function SettingsPage() {
  return (
    <section aria-label="平台配置" className="qp-page">
      <PageMasthead title="平台配置" sub="qp-web 自有设置与 Tier 2-D 数据配置可在此修改；其余 qp.toml 配置只读展示，并给出终端修改方式。" />
      <div className="qp-stack">
        <WebSettingsPanel />
        <ConfigOverview />
      </div>
    </section>
  );
}
