// Config-aware qp-data restart (the second, separate step after a Tier 2-D apply) and the BOOT_REFUSED banner with a
// one-click rollback. Shared by /settings and /modules. qp-web never restarts qp-data on its own: this is the existing
// `data-restart` write with its own request_key, ConfirmWrite and ReceiptDock entry.

import { OctagonAlert, RotateCw, Undo2 } from 'lucide-react';
import { useState } from 'react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine, useLink, useView } from '@/hooks/useRealtime';
import { useWriteGate } from '@/hooks/useWriteGate';
import {
  configCtx,
  configWriteBlock,
  configWriteErrorText,
  fetchConfigFingerprints,
  postConfigWrite,
} from '@/lib/api';
import { newRequestKey, type SubmitWriteResult } from '@/lib/writes';
import type { DataSubscribersData, RuntimeInfoData } from '@/types/wire';

import { CliCommandCard } from './CliCommandCard';
import { ConfirmWrite } from './ConfirmWrite';
import { WriteButton } from './WriteButton';

const RESTART_PRESETS = ['apply-data-config', 'config-rollback', 'operator-restart'] as const;
const DATA_RESTART_VIEWS = ['runtime_info'] as const;
/** qp_cli exit code BOOT_REFUSED, reported by qp-exec's supervisor as `rc=<code>`. */
export const DATA_BOOT_REFUSED_REASON = 'rc=72';

const sha12 = (sha: string | null | undefined) => (sha ? `${sha.slice(0, 12)}…` : '—');

/** `RUN_ID_MISMATCH`: qp-data restarted on its own (crash + auto respawn) between review and send. */
export function isRunIdMismatch(res: SubmitWriteResult): boolean {
  const env = res.env as Readonly<Record<string, unknown>> | null;
  if (!env || res.outcome !== 'REJECTED') return false;
  const detail = env['detail'];
  const reason = detail !== null && typeof detail === 'object' ? (detail as Record<string, unknown>)['reason'] : null;
  return reason === 'RUN_ID_MISMATCH' || (env['field'] === 'run_id' && env['code'] === 'E_CONFLICT');
}

function Impact({ subscribers, more }: { subscribers: number | null; more: boolean }) {
  const count = subscribers === null ? '未知' : `${subscribers}${more ? '+' : ''}`;
  return (
    <div className="flex flex-col gap-1 text-[13px] leading-5 text-[var(--fg-2)]" data-testid="data-restart-impact">
      <p className="m-0">
        当前数据订阅者（策略连接）：<strong data-testid="data-subscribers-count">{count}</strong>
        {subscribers !== null && subscribers > 0 ? '（有在线订阅者：需按开门级别确认）' : ''}
      </p>
      <p className="m-0">qp-data 在 M1 全内存运行，重启会：</p>
      <ul className="m-0 list-disc pl-5">
        <li>清空当日 Live(D) 与全部 HistoryStore（内存缓存全部重置）；</li>
        <li>断开全部策略数据连接并下发 GAP，策略需按 GAP 语义自恢复；</li>
        <li>中断进行中的 /api/data/bars 查询；重启后首批查询冷启动读穿行情源。</li>
      </ul>
    </div>
  );
}

/** Step 2 of a data-scope config change: restart qp-data so it loads `targetSha` (never sent automatically). */
export function DataRestartForConfig({ targetSha, testId = 'config-data-restart' }: { targetSha: string | null; testId?: string }) {
  const engine = useEngine();
  const ri = useView<RuntimeInfoData>('runtime_info');
  const subs = useView<DataSubscribersData>('data_subscribers');
  const gate = useWriteGate({ action: 'data-restart', scopeKey: 'GLOBAL', requiredViews: DATA_RESTART_VIEWS });
  const [pinned, setPinned] = useState<string | null>(null);
  const [mismatch, setMismatch] = useState(false);
  const running = ri.data?.data.config_sha256 ?? null;
  const runId = ri.data?.data.run_id ?? null;
  const live = targetSha !== null && running === targetSha;
  const subscribers = subs.data ? subs.data.items.length : null;
  const more = subs.data?.next_cursor != null;
  const tier = subscribers === 0 && !more ? 'B' : 'A';
  const shown = !gate.enabled
    ? gate
    : runId === null
      ? { enabled: false, reason: 'qp-data 没有运行实例 run_id：无法钉住重启对象' }
      : gate;
  const changed = pinned !== null && runId !== pinned ? 'qp-data run_id 已变化，请取消后重新审阅' : null;
  const onSettled = (res: SubmitWriteResult) => {
    setMismatch(isRunIdMismatch(res));
    if (res.outcome === 'EXECUTED' || isRunIdMismatch(res)) engine.refetch(['runtime_info', 'data_subscribers']);
  };
  return (
    <div className="flex flex-col gap-2" data-testid={testId} data-live={live ? 'true' : 'false'}>
      <p className="qp-note-line">
        目标 data_config_sha256 <code title={targetSha ?? undefined}>{sha12(targetSha)}</code> · 运行中 qp-data{' '}
        <code title={running ?? undefined}>{sha12(running)}</code> ·{' '}
        {live ? <strong data-testid="data-config-live">已生效</strong> : <strong data-testid="data-config-pending">待重启 qp-data</strong>}
      </p>
      {mismatch ? (
        <p className="qp-note-line" role="status" data-testid="data-restart-mismatch">
          {live
            ? '重启请求被拒（RUN_ID_MISMATCH）：期间 qp-data 已自行重启并加载了新配置，已生效，无需再重启。'
            : '重启请求被拒（RUN_ID_MISMATCH）：期间 qp-data 已自行重启，但运行中的配置仍不是目标版本，请再次重启。'}
        </p>
      ) : null}
      {live ? null : (
        <WriteButton
          label="重启 qp-data 使其生效…"
          icon={RotateCw}
          danger
          gate={shown}
          onClick={() => {
            setMismatch(false);
            setPinned(runId);
          }}
          testId={`${testId}-open`}
        />
      )}
      {pinned !== null ? (
        <ConfirmWrite
          open
          tier={tier}
          title="重启 qp-data 使配置生效"
          scopeKey="GLOBAL"
          testId="confirm-config-data-restart"
          reasonPresets={RESTART_PRESETS}
          confirmLabel="确认重启 qp-data"
          disabledReason={changed}
          riskAckText="我已知悉：重启会清空 qp-data 内存数据、断开全部策略数据连接并下发 GAP。"
          summary={<Impact subscribers={subscribers} more={more} />}
          write={{
            route: 'data-restart',
            params: (reason) => ({ run_id: pinned, reason: reason ?? '' }),
            requiredViews: DATA_RESTART_VIEWS,
            onSettled,
          }}
          onCancel={() => setPinned(null)}
        >
          <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" data-testid="confirm-pins">
            <dt className="font-mono text-xs text-[var(--fg-2)]">run_id</dt>
            <dd className="m-0 font-mono">{pinned}</dd>
            <dt className="font-mono text-xs text-[var(--fg-2)]">目标配置</dt>
            <dd className="m-0 font-mono">{sha12(targetSha)}</dd>
          </dl>
        </ConfirmWrite>
      ) : null}
    </div>
  );
}

/** The supervised qp-data's last exit reason, when it was a BOOT_REFUSED (e.g. a qp.managed.toml it cannot load). */
export function useDataBootRefused(): string | null {
  const ri = useView<RuntimeInfoData>('runtime_info');
  const child = ri.data?.children.find((c) => c.kind === 'data');
  const reason = child?.last_exit_reason ?? null;
  return reason === DATA_BOOT_REFUSED_REASON ? reason : null;
}

/** Red banner while qp-data keeps being refused at boot, with a one-click `qp config rollback --scope data`. */
export function DataBootRefusedBanner({ onRolledBack }: { onRolledBack?: () => void }) {
  const refused = useDataBootRefused();
  const link = useLink();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [target, setTarget] = useState<string | null>(null);
  const [unconfigured, setUnconfigured] = useState(false);
  if (refused === null && target === null) return null;
  const block = configWriteBlock(link.meta, link.writesLocked);

  async function rollback() {
    setBusy(true);
    setMsg(null);
    const fp = await fetchConfigFingerprints();
    if (!('configured' in fp)) {
      setBusy(false);
      setMsg(configWriteErrorText(fp));
      return;
    }
    if (!fp.configured || fp.base_sha256 === null || fp.managed_sha256 === null) {
      setBusy(false);
      setUnconfigured(true);
      return;
    }
    const r = await postConfigWrite('rollback', {
      ctx: configCtx(link.meta),
      request_key: newRequestKey(),
      expected: { base_sha256: fp.base_sha256, managed_sha256: fp.managed_sha256 },
      scope: 'data',
    });
    setBusy(false);
    if (!r.ok) {
      setMsg(configWriteErrorText(r));
      return;
    }
    setTarget(r.value.data_config_sha256 ?? null);
    setMsg('已回滚 qp.managed.toml 到上次应用前的版本。qp-data 会按退避自动重拉；也可立即重启使其生效。');
    onRolledBack?.();
  }

  return (
    <div className="qp-hold-banner" role="alert" data-testid="data-boot-refused-banner">
      <div className="qp-hold-banner-body flex-col items-start gap-2">
        <span className="inline-flex items-center gap-2">
          <UiIcon icon={OctagonAlert} size={18} />
          <span>
            qp-data 启动被拒（BOOT_REFUSED · 最近退出原因 <code>{refused ?? DATA_BOOT_REFUSED_REASON}</code>）：qp-exec 正在退避重拉。
            常见原因是 qp.managed.toml 的覆盖值无法加载。
          </span>
        </span>
        {msg ? (
          <span role="status" data-testid="data-boot-refused-msg">
            {msg}
          </span>
        ) : null}
        {unconfigured ? (
          <CliCommandCard
            title="在终端回滚数据配置"
            command={'qp config rollback --scope data --config <qp.toml>'}
            note="网页配置写入未启用（config_management = off）"
          />
        ) : null}
        {target !== null ? <DataRestartForConfig targetSha={target} testId="boot-refused-data-restart" /> : null}
      </div>
      {target === null ? (
        <Button
          size="sm"
          variant="danger"
          disabled={busy || block !== null}
          title={block ?? undefined}
          aria-busy={busy}
          onClick={() => void rollback()}
          data-testid="data-boot-refused-rollback"
        >
          <UiIcon icon={Undo2} size={14} />
          <span>{busy ? '回滚中…' : '一键回滚数据配置'}</span>
        </Button>
      ) : null}
    </div>
  );
}
