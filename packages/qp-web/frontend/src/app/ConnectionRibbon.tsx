import { OctagonAlert, Play, RotateCw, Users, WifiOff, type LucideIcon } from 'lucide-react';
import { useState, type ReactElement } from 'react';

import { BootRefusalNotice, useBootRefusal } from '@/components/domain/BootRefusalNotice';
import { ConfirmWrite, type ConfirmResult } from '@/components/domain/ConfirmWrite';
import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine, useLink } from '@/hooks/useRealtime';
import { postJson } from '@/lib/api';
import type { VerStr } from '@/lib/num';
import type { LinkSnap } from '@/lib/realtime';
import { errorText, newRequestKey } from '@/lib/writes';

export type RibbonKind = 'disconnected' | 'capacity' | 'hot-upgrade' | 'unresponsive' | 'lost' | 'stopped_clean' | 'not_running';

export interface RibbonItem {
  readonly kind: RibbonKind;
  readonly tone: 'warn' | 'danger' | 'stale';
  readonly icon: LucideIcon;
  readonly role: 'alert' | 'status';
  readonly text: string;
  readonly action?: 'start' | 'reload';
}

/** Pure: which 32px anomaly bars the link state calls for (none when healthy). */
export function ribbonItems(link: Pick<LinkSnap, 'transport' | 'writesLocked' | 'meta'>): RibbonItem[] {
  const out: RibbonItem[] = [];
  if (link.transport === 'capacity') {
    const max = link.meta?.web.sse_clients_max ?? '4';
    out.push({
      kind: 'capacity',
      tone: 'warn',
      icon: Users,
      role: 'alert',
      text: `已有 ${max} 个控制台窗口在线：本页未接入实时，全部视图按过期显示，30 秒后重试；写操作已禁用。`,
    });
  } else if (link.transport === 'dead') {
    out.push({
      kind: 'disconnected',
      tone: 'danger',
      icon: WifiOff,
      role: 'alert',
      text: '控制台已断开 · 正在按 1→2→5 秒退避重连本机 qp-web；期间全部写操作（含暂停/冻结）已禁用。',
    });
  }
  if (link.writesLocked) {
    out.push({
      kind: 'hot-upgrade',
      tone: 'danger',
      icon: OctagonAlert,
      role: 'alert',
      text: '控制台已升级，请刷新：为防止旧前端代码误写，已锁死全部写操作。',
      action: 'reload',
    });
  }
  const exec = link.meta?.exec;
  switch (exec?.state) {
    case 'unresponsive':
      out.push({
        kind: 'unresponsive',
        tone: 'stale',
        icon: WifiOff,
        role: 'status',
        text: '执行根响应超时：全页视图已标为 STALE，仅允许明确窄范围的暂停或冻结。',
      });
      break;
    case 'lost':
      out.push({
        kind: 'lost',
        tone: 'warn',
        icon: WifiOff,
        role: 'status',
        text: '失联 · 执行根进程可能仍在，但控制通道已断开：请用本机 CLI 检查（qp admin status）。',
      });
      break;
    case 'stopped_clean':
      out.push({
        kind: 'stopped_clean',
        tone: 'stale',
        icon: WifiOff,
        role: 'status',
        text: '已停机（清洁）· 执行根已按流程停机，下方为最近已知状态。',
      });
      break;
    case 'not_running':
      out.push({
        kind: 'not_running',
        tone: 'stale',
        icon: WifiOff,
        role: 'status',
        text: exec.start.allowed
          ? '未运行 · 未见清洁停机记录；可从此处发起平台启动（需确认）。'
          : `未运行 · 未见清洁停机记录${exec.start.reason ? `；当前不可从网页启动（${exec.start.reason}）` : ''}。`,
        ...(exec.start.allowed ? { action: 'start' as const } : {}),
      });
      break;
    default:
      break;
  }
  return out;
}

const START_REASON_TEXT: Readonly<Record<string, string>> = {
  LAUNCH_IN_FLIGHT: '已有一次启动尝试在进行中（不会排队补发）',
  EXEC_LIVE: '执行根已在运行',
  EXEC_LOST: '执行根可能仍在运行（失联）：请先用本机 CLI 检查（qp admin status）',
  CONNECTING: '正在连接执行根',
  IDENTITY_UNCERTAIN: '无法确认执行根身份（状态文件不可读）：请用本机 CLI 检查',
  RUNNING: '执行根已在运行',
};

export function startReasonText(reason: string | null | undefined): string {
  if (!reason) return '当前不可从网页启动';
  return START_REASON_TEXT[reason] ?? `当前不可从网页启动（${reason}）`;
}

export function startBlockedReason(link: Pick<LinkSnap, 'transport' | 'writesLocked' | 'meta'>): string | null {
  if (link.writesLocked) return '控制台已升级或实例已变更，请刷新页面后再操作';
  if (link.transport !== 'stream') return '控制台事件流未连接，禁止发起启动';
  if (link.meta === null) return '等待 /api/meta 返回…';
  if (!link.meta.exec.start.allowed) return startReasonText(link.meta.exec.start.reason);
  return null;
}

type StartPhase = 'review' | 'sending' | 'done';

/**
 * Platform start confirmation: `POST /api/platform/start {launch_key, observed_boot_seq}`. The launch key and the
 * observed boot are frozen when the review opens; `409 E_STALE_BOOT` refreshes meta and demands a new
 * confirmation; never retried automatically.
 */
export function StartPlatformDialog({ onClose, onUnconfigured }: { onClose: () => void; onUnconfigured: () => void }) {
  const engine = useEngine();
  const link = useLink();
  const [frozen, setFrozen] = useState(() => ({
    launchKey: newRequestKey(),
    observed: (engine.getLinkSnapshot().meta?.exec.observed_boot_seq ?? null) as VerStr | null,
  }));
  const [phase, setPhase] = useState<StartPhase>('review');
  const [result, setResult] = useState<ConfirmResult | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const finish = (r: ConfirmResult) => {
    setResult(r);
    setPhase('done');
    void engine.pollMeta();
  };

  const send = async () => {
    setNotice(null);
    setPhase('sending');
    const { launchKey, observed } = frozen;
    const reply = await postJson('/api/platform/start', { launch_key: launchKey, observed_boot_seq: observed });
    const env = (reply.env ?? {}) as Readonly<Record<string, unknown>>;
    const code = typeof env['code'] === 'string' ? env['code'] : null;
    if (reply.http === 202) {
      const tail = typeof env['launch_key_tail'] === 'string' ? env['launch_key_tail'] : launchKey.slice(-6);
      const pid = typeof env['pid'] === 'string' ? env['pid'] : '—';
      finish({
        kind: 'EXECUTED',
        title: '已发起启动',
        detail: `启动尝试 …${tail}（pid ${pid}）已派生；执行根接管后横幅会自动消失。最终由执行根的数据库锁裁定，重复启动不会生效。`,
        requestKey: launchKey,
      });
      return;
    }
    if (reply.http === 409 && code === 'E_STALE_BOOT') {
      await engine.pollMeta();
      const fromServer = typeof env['observed_boot_seq'] === 'string' ? (env['observed_boot_seq'] as VerStr) : null;
      const observedNow = fromServer ?? engine.getLinkSnapshot().meta?.exec.observed_boot_seq ?? null;
      setFrozen({ launchKey: newRequestKey(), observed: observedNow });
      setNotice(
        `平台启动状态已变化（已观测启动序号 ${observed ?? '无'} → ${observedNow ?? '无'}），已刷新状态：请核对后重新确认。`,
      );
      setPhase('review');
      return;
    }
    if (reply.http === 409 && code === 'E_START_BLOCKED') {
      const reason = typeof env['reason'] === 'string' ? env['reason'] : null;
      finish({ kind: 'REJECTED', title: '未启动', detail: startReasonText(reason), code, requestKey: launchKey });
      return;
    }
    if (reply.http === 501 && code === 'E_LAUNCH_UNCONFIGURED') {
      onUnconfigured();
      finish({
        kind: 'REJECTED',
        title: '未配置网页启动',
        detail: '本机 qp-web 未配置启动命令，网页启动入口已隐藏：请在本机终端运行 qp up。',
        code,
        requestKey: launchKey,
      });
      return;
    }
    if (reply.http !== null && reply.http >= 400 && reply.http < 500) {
      finish({ kind: 'REJECTED', title: '未启动', detail: errorText(code), code, requestKey: launchKey });
      return;
    }
    if (code === 'E_SPAWN_FAILED') {
      const detail = typeof env['detail'] === 'string' ? `（${env['detail']}）` : '';
      finish({ kind: 'REJECTED', title: '启动失败', detail: `无法派生执行根进程${detail}。`, code, requestKey: launchKey });
      return;
    }
    finish({
      kind: 'UNKNOWN',
      title: '结果未知 · 可能已发起启动',
      detail: '未收到可解析的应答：请勿重复点击，等待横幅更新或用本机 CLI 检查（qp admin status）。',
      code,
      requestKey: launchKey,
    });
  };

  return (
    <ConfirmWrite
      open
      tier="B"
      title="启动平台（qp-exec）"
      scopeKey="GLOBAL"
      summary="将按本机配置的启动命令派生执行根；启动后各策略仍需按上次运行清单逐个恢复。"
      confirmLabel="确认启动"
      reasonRequired={false}
      disabledReason={phase === 'review' ? startBlockedReason(link) : null}
      inFlight={phase === 'sending'}
      progress="已发送 · 正在等待 qp-web 派生执行根（不会自动重试）…"
      notice={
        notice ? (
          <p className="qp-why" role="alert" data-testid="start-reconfirm">
            {notice}
          </p>
        ) : null
      }
      result={result}
      requestKey={frozen.launchKey}
      onConfirm={() => void send()}
      onCancel={onClose}
      testId="start-platform-confirm"
    />
  );
}

/**
 * Anomaly bars under the top bar. The ribbon owns the platform-start flow; `onStart` is accepted only for
 * backward compatibility and is not called.
 */
export const ConnectionRibbon: (props: { readonly onStart?: () => void }) => ReactElement = function ConnectionRibbon() {
  const link = useLink();
  const [startOpen, setStartOpen] = useState(false);
  const [unconfigured, setUnconfigured] = useState(false);
  const offline = link.meta?.exec.state === 'not_running' || link.meta?.exec.state === 'stopped_clean';
  // While qp-exec is down, show why its last start was refused (run/boot_refusal.json), if it was.
  const refusal = useBootRefusal(offline && !link.writesLocked);
  const items = ribbonItems(link).map((r) =>
    r.action === 'start' && unconfigured
      ? { ...r, action: undefined, text: '未运行 · 本机 qp-web 未配置网页启动：请在本机终端运行 qp up。' }
      : r,
  );
  return (
    <div className="qp-ribbon-area">
      {items.map((r) => (
        <div key={r.kind} className="qp-ribbon" data-tone={r.tone} data-kind={r.kind} role={r.role}>
          <UiIcon icon={r.icon} size={14} />
          <span className="qp-ribbon-text">{r.text}</span>
          {r.action === 'start' ? (
            <Button size="sm" variant="primary" onClick={() => setStartOpen(true)} data-testid="ribbon-start">
              <UiIcon icon={Play} size={14} />
              <span>启动平台…</span>
            </Button>
          ) : null}
          {r.action === 'reload' ? (
            <Button size="sm" onClick={() => window.location.reload()}>
              <UiIcon icon={RotateCw} size={14} />
              <span>刷新页面</span>
            </Button>
          ) : null}
        </div>
      ))}
      {offline ? <BootRefusalNotice refusal={refusal} /> : null}
      {startOpen ? (
        <StartPlatformDialog onClose={() => setStartOpen(false)} onUnconfigured={() => setUnconfigured(true)} />
      ) : null}
    </div>
  );
};
