import { OctagonAlert, Play, RotateCw, Users, WifiOff, type LucideIcon } from 'lucide-react';

import { Button } from '@/components/ui/Button';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink } from '@/hooks/useRealtime';
import type { LinkSnap } from '@/lib/realtime';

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

export function ConnectionRibbon({ onStart }: { onStart: () => void }) {
  const link = useLink();
  const items = ribbonItems(link);
  if (items.length === 0) return <div className="qp-ribbon-area" />;
  return (
    <div className="qp-ribbon-area">
      {items.map((r) => (
        <div key={r.kind} className="qp-ribbon" data-tone={r.tone} data-kind={r.kind} role={r.role}>
          <UiIcon icon={r.icon} size={14} />
          <span className="qp-ribbon-text">{r.text}</span>
          {r.action === 'start' ? (
            <Button size="sm" variant="primary" onClick={onStart}>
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
    </div>
  );
}
