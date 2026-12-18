// Manual VERIFY / PREFETCH of whole finalised history days of the bound SIGNAL source (data_maint, Tier B).
// The form is edited outside the confirm dialog; opening the review pins run_id + feed_instance + the parameters and
// freezes the request_key, so any later change means cancelling and reviewing again.

import { RefreshCw, ShieldCheck } from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';

import { ConfirmWrite } from '@/components/domain/ConfirmWrite';
import { WriteButton, type WriteButtonGate } from '@/components/domain/WriteButton';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { NativeSelect } from '@/components/ui/NativeSelect';
import { UiIcon } from '@/components/ui/UiIcon';
import { useEngine, useView } from '@/hooks/useRealtime';
import { useWriteGate } from '@/hooks/useWriteGate';
import { BAR_PERIODS, DATA_ADJUST_MODES, type BarPeriod, type DataAdjustMode, type DataMaintOp } from '@/lib/api';
import { calendarSpanDays, dateInputToDay, isCalendarDay } from '@/lib/time';
import type { SubmitWriteResult } from '@/lib/writes';
import type { OperationsData, RuntimeInfoData } from '@/types/wire';

import type { DataSummaryState } from './useDataSummary';

const MAINT_VIEWS = ['runtime_info', 'operations'] as const;
const SYMBOL_RE = /^[0-9]{6}\.(SH|SZ)$/;
const REASON_PRESETS = ['vendor-revision', 'cache-check', 'prewarm'] as const;
/** Upper bound of bars per trading day, for the row estimate in the review. */
const BARS_PER_DAY: Readonly<Record<BarPeriod, number>> = { '1m': 240, '5m': 48, '15m': 16, '30m': 8, '60m': 4, '120m': 2, '1d': 1 };
export const OP_LABEL: Readonly<Record<DataMaintOp, string>> = { VERIFY: '校验重拉', PREFETCH: '预热' };

export function spanLimitDays(period: BarPeriod): number {
  return period === '1d' ? 366 : 31;
}

interface MaintForm {
  readonly op: DataMaintOp;
  readonly symbol: string;
  readonly period: BarPeriod;
  readonly adjust: DataAdjustMode;
  /** `YYYYMMDD` or '' */
  readonly start: string;
  readonly end: string;
}

interface Pinned {
  readonly run_id: string;
  readonly feed_instance: string;
  readonly op: DataMaintOp;
  readonly source_id: string;
  readonly symbol: string;
  readonly period: BarPeriod;
  readonly adjust_mode: DataAdjustMode;
  readonly start_day: string;
  readonly end_day: string;
  readonly days: number;
  readonly heavyGate: boolean;
}

/** Why the form cannot be reviewed as filled in (null when it can). */
export function maintFormError(f: MaintForm, readAnchorDay: string | null): string | null {
  if (!SYMBOL_RE.test(f.symbol)) return '标的须为 6 位代码加 .SH / .SZ（如 600519.SH）';
  if (!isCalendarDay(f.start) || !isCalendarDay(f.end)) return '请选择起始日与截止日';
  const span = calendarSpanDays(f.start, f.end);
  if (span === null) return '起始日不能晚于截止日';
  const limit = spanLimitDays(f.period);
  if (span > limit) return `${f.period} 单次最多 ${limit} 个自然日（当前 ${span} 天）`;
  if (readAnchorDay !== null && f.end >= readAnchorDay) return `截止日须早于 qp-data 读锚日 ${readAnchorDay}（只维护已定稿的历史日）`;
  return null;
}

function combine(gate: WriteButtonGate, precondition: string | null): WriteButtonGate {
  if (!gate.enabled) return gate;
  return precondition === null ? gate : { enabled: false, reason: precondition };
}

function PinList({ rows }: { rows: readonly (readonly [string, string])[] }) {
  return (
    <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[13px]" data-testid="confirm-pins">
      {rows.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="font-mono text-xs text-[var(--fg-2)]">{k}</dt>
          <dd className="m-0 font-mono" data-pin={k}>
            {v}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function Impact({ pin }: { pin: Pinned }) {
  const lines: ReactNode[] = [
    pin.op === 'VERIFY'
      ? '重拉上游，逐日与缓存块或淘汰摘要比对；不写缓存、不触碰锚日守卫，只给出逐日结论。'
      : '按与策略读穿完全相同的规则载入缺失的历史日块（含校验与摘要冲突检查）；冲突日不写入。',
    '不改变任何策略已收到或将收到的数据内容；不发 GAP / SOURCE_CHANGED / feed_changed；不加入次日自动预热。',
  ];
  if (pin.op === 'PREFETCH' && pin.adjust_mode === 'FRONT_RATIO') {
    lines.push(
      'FRONT_RATIO：首次核验可能多 1 次前一交易日收盘查询，且可能按锚日守卫清除该标的错锚的前复权缓存（与策略读穿相同）。',
    );
  }
  if (pin.op === 'VERIFY' && pin.adjust_mode === 'FRONT_RATIO') {
    lines.push('FRONT_RATIO：只与当前锚日的已缓存块比较，冲突也可能来自上游锚日尚未同步。');
  }
  if (pin.heavyGate) lines.push('该源受 heavy_gate 约束：交易日 09:15–15:30 qp-data 会拒绝维护（E_MAINT_WINDOW）。');
  lines.push('发现冲突（供应商回溯修订）时不会改写缓存；采纳修订的唯一方式是重启 qp-data。');
  return (
    <ul className="m-0 flex list-disc flex-col gap-1 pl-5 text-[13px] leading-5 text-[var(--fg-2)]" data-testid="data-maint-impact">
      {lines.map((l, i) => (
        <li key={i}>{l}</li>
      ))}
    </ul>
  );
}

/** The maintenance form of one source page; the whole area is disabled unless this is the bound SIGNAL source. */
export function DataMaintPanel({ sourceId, summary }: { sourceId: string; summary: DataSummaryState }) {
  const ids = { op: useId(), symbol: useId(), period: useId(), adjust: useId(), start: useId(), end: useId() };
  const engine = useEngine();
  const ri = useView<RuntimeInfoData>('runtime_info');
  const ops = useView<OperationsData>('operations');
  const gate = useWriteGate({ action: 'data-maint', scopeKey: 'GLOBAL', requiredViews: MAINT_VIEWS, views: { operations: ops } });
  const [form, setForm] = useState<MaintForm>({ op: 'VERIFY', symbol: '', period: '1d', adjust: 'NONE', start: '', end: '' });
  const [pinned, setPinned] = useState<Pinned | null>(null);
  const [accepted, setAccepted] = useState<string | null>(null);

  const data = ri.data?.data;
  const runId = data?.run_id ?? null;
  const feedInstance = data?.feed_instance ?? null;
  const body = summary.body;
  const bound = body?.bound_signal_source ?? null;
  const caps = body?.sources.find((s) => s.source_id === sourceId)?.caps ?? null;
  const active = ops.data?.items.find((o) => o.action === 'data_maint' && (o.state === 'ACCEPTED' || o.state === 'RUNNING'));

  // Area-level refusal: the console cannot prove this page is the bound SIGNAL source.
  const areaBlock =
    body === null
      ? summary.phase === 'error'
        ? `无法确认当前绑定的 SIGNAL 源（qp-data 检视摘要不可用：${summary.errorCode ?? '未知'}）`
        : '正在读取 qp-data 检视摘要…'
      : bound !== sourceId
        ? `只能维护当前绑定的 SIGNAL 源（当前绑定：${bound ?? '无'}）`
        : null;
  const precondition =
    areaBlock ??
    (runId === null || feedInstance === null
      ? 'qp-data 没有运行实例（run_id / feed_instance 缺失）：无法钉住维护对象'
      : body !== null && body.feed_instance !== feedInstance
        ? '检视摘要与运行信息不是同一个 qp-data 实例：请刷新摘要'
        : !(data?.maint_ops ?? []).includes(form.op)
          ? `此 qp-data 未声明维护操作 ${form.op}`
          : active
            ? `已有进行中的维护 ${active.operation_id}：同一时刻只允许一个`
            : caps !== null && !caps.supported_adjust_modes.includes(form.adjust)
              ? `该源不支持复权模式 ${form.adjust}`
              : maintFormError(form, body?.day ?? null));
  const shown = combine(gate, precondition);

  const changed =
    pinned !== null && (runId !== pinned.run_id || feedInstance !== pinned.feed_instance)
      ? 'qp-data 实例已变化（run_id / feed_instance），请取消后重新审阅'
      : null;

  const onSettled = (res: SubmitWriteResult) => {
    if (res.outcome !== 'EXECUTED') return;
    const result = res.env && 'result' in res.env ? (res.env.result as { operation_id?: unknown } | null) : null;
    setAccepted(typeof result?.operation_id === 'string' ? result.operation_id : null);
    engine.refetch(['operations', 'runtime_info']);
    summary.refresh();
  };

  const review = () => {
    if (runId === null || feedInstance === null) return;
    setAccepted(null);
    setPinned({
      run_id: runId,
      feed_instance: feedInstance,
      op: form.op,
      source_id: sourceId,
      symbol: form.symbol,
      period: form.period,
      adjust_mode: form.adjust,
      start_day: form.start,
      end_day: form.end,
      days: calendarSpanDays(form.start, form.end) ?? 0,
      heavyGate: caps?.heavy_gate ?? false,
    });
  };

  const set = (patch: Partial<MaintForm>) => setForm((f) => ({ ...f, ...patch }));
  const day = (v: string) => (v.length === 8 ? `${v.slice(0, 4)}-${v.slice(4, 6)}-${v.slice(6)}` : '');

  return (
    <section className="qp-panel-quiet qp-subsection" aria-label="手动维护" data-testid="data-maint-panel" data-area={areaBlock === null ? 'enabled' : 'disabled'}>
      <div className="qp-section-head">
        <h2 className="qp-section-title">
          <UiIcon icon={ShieldCheck} size={16} />
          <span>手动维护（校验重拉 / 预热）</span>
          {bound ? <span className="qp-section-count">绑定 SIGNAL 源 {bound}</span> : null}
        </h2>
        <Button size="sm" onClick={summary.refresh} disabled={summary.phase === 'loading'} data-testid="data-maint-refresh">
          <UiIcon icon={RefreshCw} size={14} />
          <span>刷新摘要</span>
        </Button>
      </div>
      <p className="qp-module-quiet">
        只作用于读锚日 D 之前已定稿的整日历史块；不编辑任何 Bar、不改当日实时数据。仅当前绑定的 SIGNAL 源可维护。
      </p>
      {areaBlock !== null ? (
        <p className="qp-write-why" role="status" data-testid="data-maint-area-block">
          {areaBlock}
        </p>
      ) : null}
      <fieldset disabled={areaBlock !== null} className="m-0 flex flex-wrap items-end gap-4 border-0 p-0" data-testid="data-maint-form">
        <legend className="sr-only">维护参数</legend>
        <div className="qp-field">
          <label htmlFor={ids.op} className="qp-label">
            操作
          </label>
          <NativeSelect id={ids.op} value={form.op} onChange={(e) => set({ op: e.currentTarget.value === 'PREFETCH' ? 'PREFETCH' : 'VERIFY' })}>
            <option value="VERIFY">VERIFY（校验重拉，零写入）</option>
            <option value="PREFETCH">PREFETCH（预热，补缺块）</option>
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.symbol} className="qp-label">
            标的
          </label>
          <Input id={ids.symbol} value={form.symbol} placeholder="600519.SH" autoComplete="off" spellCheck={false} onChange={(e) => set({ symbol: e.currentTarget.value.trim() })} />
        </div>
        <div className="qp-field">
          <label htmlFor={ids.period} className="qp-label">
            周期
          </label>
          <NativeSelect id={ids.period} value={form.period} onChange={(e) => set({ period: e.currentTarget.value as BarPeriod })}>
            {BAR_PERIODS.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.adjust} className="qp-label">
            复权
          </label>
          <NativeSelect id={ids.adjust} value={form.adjust} onChange={(e) => set({ adjust: e.currentTarget.value as DataAdjustMode })}>
            {DATA_ADJUST_MODES.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="qp-field">
          <label htmlFor={ids.start} className="qp-label">
            起始日
          </label>
          <Input id={ids.start} type="date" value={day(form.start)} onChange={(e) => set({ start: dateInputToDay(e.currentTarget.value) })} />
        </div>
        <div className="qp-field">
          <label htmlFor={ids.end} className="qp-label">
            截止日（含，早于 D{body?.day ? ` = ${body.day}` : ''}）
          </label>
          <Input id={ids.end} type="date" value={day(form.end)} onChange={(e) => set({ end: dateInputToDay(e.currentTarget.value) })} />
        </div>
        <WriteButton label="审阅维护…" icon={ShieldCheck} gate={shown} onClick={review} testId="write-data-maint" />
      </fieldset>
      {accepted ? (
        <p className="qp-module-quiet" role="status" data-testid="data-maint-accepted">
          已受理 <code>{accepted}</code>：进度与逐日结论见下方「维护记录」。
        </p>
      ) : null}
      {pinned !== null ? (
        <ConfirmWrite
          open
          tier="B"
          title={`${OP_LABEL[pinned.op]} · ${pinned.symbol} ${pinned.period} ${pinned.adjust_mode}`}
          scopeKey="GLOBAL"
          testId="confirm-data-maint"
          reasonPresets={REASON_PRESETS}
          confirmLabel={`确认${OP_LABEL[pinned.op]}`}
          disabledReason={changed}
          summary={<Impact pin={pinned} />}
          write={{
            route: 'data-maint',
            params: (reason) => ({
              run_id: pinned.run_id,
              feed_instance: pinned.feed_instance,
              op: pinned.op,
              source_id: pinned.source_id,
              symbol: pinned.symbol,
              period: pinned.period,
              adjust_mode: pinned.adjust_mode,
              start_day: pinned.start_day,
              end_day: pinned.end_day,
              reason: reason ?? '',
            }),
            requiredViews: MAINT_VIEWS,
            views: { operations: ops },
            onSettled,
          }}
          onCancel={() => setPinned(null)}
        >
          <PinList
            rows={[
              ['op', pinned.op],
              ['source_id', pinned.source_id],
              ['series', `${pinned.symbol} ${pinned.period} ${pinned.adjust_mode}`],
              ['range', `${pinned.start_day} – ${pinned.end_day}`],
              ['自然日', `${pinned.days}（交易日数以 qp-data 日历为准）`],
              ['估算行数', `≤ ${pinned.days * BARS_PER_DAY[pinned.period]}`],
              ['run_id', pinned.run_id],
              ['feed_instance', pinned.feed_instance],
            ]}
          />
        </ConfirmWrite>
      ) : null}
    </section>
  );
}
