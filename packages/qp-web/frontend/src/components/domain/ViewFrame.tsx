import { CircleAlert, CircleDashed, Inbox, ListFilter, LockKeyhole, RotateCcw, RotateCw, Users, WifiOff } from 'lucide-react';
import { useEffect, useState, type ReactNode } from 'react';

import { Button } from '@/components/ui/Button';
import { Skeleton } from '@/components/ui/Skeleton';
import { UiIcon } from '@/components/ui/UiIcon';
import { useLink } from '@/hooks/useRealtime';
import type { UsStr } from '@/lib/num';
import type { UiTransportKind, ViewSlot } from '@/lib/realtime';
import type { ExecLinkState } from '@/types/wire';

import { ManualHoldBanner } from './ManualHoldBanner';
import { StaleBoundary } from './StaleBoundary';

/** `data-state` vocabulary of every view container (§3.3); `ready` is the normal state. */
export type FrameState =
  | 'ready'
  | 'loading'
  | 'empty'
  | 'error'
  | 'stale'
  | 'subs-clipped'
  | 'offline'
  | 'disconnected'
  | 'capacity'
  | 'capability';

export const OFFLINE_EXEC_STATES: ReadonlySet<ExecLinkState> = new Set<ExecLinkState>([
  'lost',
  'stopped_clean',
  'not_running',
  'unresponsive',
]);

export interface FrameInput {
  readonly status: ViewSlot['status'];
  readonly transport: UiTransportKind;
  readonly execState: ExecLinkState | null;
  readonly isEmpty?: boolean;
  readonly missingCapability?: string | null;
}

/** Pure precedence: capability > link (capacity, disconnected, offline) > slot (error, loading, clipped, stale) > empty. */
export function resolveFrameState(i: FrameInput): FrameState {
  if (i.missingCapability) return 'capability';
  if (i.transport === 'capacity') return 'capacity';
  if (i.transport === 'dead') return 'disconnected';
  if (i.execState !== null && OFFLINE_EXEC_STATES.has(i.execState)) return 'offline';
  if (i.status === 'error') return 'error';
  if (i.status === 'loading') return 'loading';
  if (i.status === 'subs-clipped') return 'subs-clipped';
  if (i.status === 'stale') return 'stale';
  return i.isEmpty ? 'empty' : 'ready';
}

const STALE_LIKE: ReadonlySet<FrameState> = new Set<FrameState>([
  'stale',
  'subs-clipped',
  'offline',
  'disconnected',
  'capacity',
]);

/** States whose (last-known) data is shown inside the STALE boundary. */
export function frameIsStale(state: FrameState): boolean {
  return STALE_LIKE.has(state);
}

const OFFLINE_TEXT: Readonly<Record<string, string>> = {
  lost: '失联 · 执行根控制通道失联，请用本机 CLI 检查',
  stopped_clean: '已停机（清洁）· 下方为最近已知状态',
  not_running: '未运行 · 未见清洁停机记录，下方为最近已知状态',
  unresponsive: '实时 · 无响应 · 下方为最近已知状态',
};

export interface ViewFrameProps {
  /** Canonical view key, emitted as data-view-key. */
  readonly viewKey: string;
  readonly state: FrameState;
  /** Whether a snapshot (possibly stale) exists to render. */
  readonly hasData: boolean;
  /** The snapshot exists but has no business rows (drives `empty` and "最近已知为空（已过期）"). */
  readonly empty?: boolean;
  readonly title?: ReactNode;
  readonly actions?: ReactNode;
  readonly sampleUs?: UsStr | string | null;
  readonly staleReason?: string | null;
  readonly errorCode?: string | null;
  readonly execState?: ExecLinkState | null;
  readonly onRetry?: () => void;
  readonly emptyText?: ReactNode;
  readonly onClearFilter?: () => void;
  readonly hold?: { readonly holds: number; readonly pauses: number } | null;
  readonly capability?: { readonly name: string; readonly detail?: ReactNode } | null;
  readonly skeletonRows?: number;
  readonly className?: string;
  readonly testId?: string;
  readonly children: ReactNode;
}

const SLOW_LOADING_MS = 5000;

function Line({ icon, tone, role, children }: { icon: typeof Inbox; tone: string; role?: 'status' | 'alert'; children: ReactNode }) {
  return (
    <div className="qp-frame-line" data-tone={tone} role={role}>
      <UiIcon icon={icon} size={16} />
      <span>{children}</span>
    </div>
  );
}

export function ViewFrame({
  viewKey,
  state,
  hasData,
  empty = false,
  title,
  actions,
  sampleUs = null,
  staleReason = null,
  errorCode = null,
  execState = null,
  onRetry,
  emptyText,
  onClearFilter,
  hold = null,
  capability = null,
  skeletonRows = 3,
  className,
  testId,
  children,
}: ViewFrameProps) {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (state !== 'loading') return undefined;
    const t = setTimeout(() => setSlow(true), SLOW_LOADING_MS);
    return () => {
      clearTimeout(t);
      setSlow(false);
    };
  }, [state]);

  const staleLike = STALE_LIKE.has(state);
  const holdActive = hold !== null && (hold.holds > 0 || hold.pauses > 0);

  let line: ReactNode = null;
  switch (state) {
    case 'loading':
      line = slow ? (
        <Line icon={CircleDashed} tone="muted" role="status">
          等待首次快照 · 本机 qp-web
        </Line>
      ) : null;
      break;
    case 'error':
      line = (
        <div className="qp-frame-line" data-tone="danger" role="alert">
          <UiIcon icon={CircleAlert} size={16} />
          <span>
            读取失败 · <code>{errorCode ?? 'UNKNOWN'}</code>
          </span>
          {onRetry ? (
            <Button size="sm" onClick={onRetry}>
              <UiIcon icon={RotateCw} size={14} />
              <span>重试</span>
            </Button>
          ) : null}
        </div>
      );
      break;
    case 'empty':
      line = (
        <div className="qp-frame-line" data-tone="muted" role="status">
          <UiIcon icon={onClearFilter ? ListFilter : Inbox} size={16} />
          <span>{emptyText ?? '当前视图没有记录'}</span>
          {onClearFilter ? (
            <Button size="sm" onClick={onClearFilter}>
              <UiIcon icon={RotateCcw} size={14} />
              <span>清除筛选</span>
            </Button>
          ) : null}
        </div>
      );
      break;
    case 'stale':
      line = empty ? (
        <Line icon={Inbox} tone="stale" role="status">
          最近已知为空（已过期）
        </Line>
      ) : null;
      break;
    case 'subs-clipped':
      line = (
        <Line icon={ListFilter} tone="warn" role="status">
          未订阅（超出上限）· 关闭其他标签页或折叠面板后自动恢复
        </Line>
      );
      break;
    case 'offline':
      line = (
        <Line icon={WifiOff} tone="stale" role="status">
          {OFFLINE_TEXT[execState ?? ''] ?? '执行根离线 · 下方为最近已知状态'}
        </Line>
      );
      break;
    case 'disconnected':
      line = (
        <Line icon={WifiOff} tone="danger" role="alert">
          控制台已断开 · 1→2→5s 重连；期间全部写操作已禁用
        </Line>
      );
      break;
    case 'capacity':
      line = (
        <Line icon={Users} tone="warn" role="alert">
          已有 4 个控制台窗口在线 · 本页未接入实时，30s 后重试
        </Line>
      );
      break;
    case 'capability':
      // A supplied CapabilityNotice/CliCommandCard carries the explanation itself.
      line = capability?.detail ? null : (
        <div className="qp-frame-line" data-tone="muted" role="status">
          <UiIcon icon={LockKeyhole} size={16} />
          <span>此 qp-exec 未声明 {capability?.name ?? '所需能力'}，请改用 CLI</span>
        </div>
      );
      break;
    default:
      break;
  }

  const emptyStale = staleLike && !hasData;
  const body =
    state === 'loading' && !hasData ? (
      <Skeleton rows={skeletonRows} />
    ) : state === 'error' && !hasData ? null : emptyStale ? (
      <div className="qp-frame-line" data-tone="stale">
        <UiIcon icon={Inbox} size={16} />
        <span>尚无最近已知快照</span>
      </div>
    ) : (
      children
    );

  return (
    <section
      className={className ? `qp-view ${className}` : 'qp-view'}
      data-testid={testId}
      data-view-key={viewKey}
      data-state={state}
      data-hold={holdActive ? 'true' : undefined}
      aria-busy={state === 'loading' ? true : undefined}
    >
      {holdActive && hold ? <ManualHoldBanner holds={hold.holds} pauses={hold.pauses} /> : null}
      <StaleBoundary
        stale={staleLike}
        sampleUs={sampleUs}
        reason={state === 'stale' ? staleReason : state === 'subs-clipped' ? null : state.toUpperCase()}
        badge={
          state === 'subs-clipped' ? (
            <span className="qp-clip-badge">
              <UiIcon icon={ListFilter} size={14} />
              <span>未订阅（超出上限）</span>
            </span>
          ) : null
        }
      >
        {title || actions ? (
          <div className="qp-section-head">
            {title ? <h2 className="qp-section-title">{title}</h2> : <span />}
            {actions}
          </div>
        ) : null}
        {state === 'empty' ? null : line}
        {state === 'capability' && capability?.detail ? capability.detail : null}
        {body}
        {/* Empty: the table header stays and the single empty line sits right under it. */}
        {state === 'empty' ? line : null}
      </StaleBoundary>
    </section>
  );
}

export interface UseViewFrameOptions {
  readonly isEmpty?: boolean;
  readonly missingCapability?: string | null;
}

/** Live wiring: derive ViewFrame props from a view slot and the link store. */
export function useViewFrame(
  slot: ViewSlot<unknown>,
  opts: UseViewFrameOptions = {},
): Pick<ViewFrameProps, 'viewKey' | 'state' | 'hasData' | 'empty' | 'sampleUs' | 'staleReason' | 'errorCode' | 'execState'> {
  const link = useLink();
  const execState = link.meta?.exec.state ?? null;
  const state = resolveFrameState({
    status: slot.status,
    transport: link.transport,
    execState,
    isEmpty: opts.isEmpty ?? false,
    missingCapability: opts.missingCapability ?? null,
  });
  return {
    viewKey: slot.key,
    state,
    hasData: slot.meta !== null,
    empty: opts.isEmpty ?? false,
    sampleUs: slot.meta?.as_of_us ?? null,
    staleReason: slot.staleReason,
    errorCode: slot.errorCode,
    execState,
  };
}
