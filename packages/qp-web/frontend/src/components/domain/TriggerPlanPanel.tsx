import { CalendarClock, Clock3 } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';
import { cmpDec, isDecStr, type DecStr } from '@/lib/num';

import { Num } from './Num';
import { StatusPill } from './StatusPill';

// Mirrors qp_contracts.model.trigger.{ScheduleSummary, WindowSummary, TriggerPlanSummary, TriggerCounters};
// every integer arrives as a decimal string (qp_web.intcodec).

export interface ScheduleSummary {
  readonly id: string;
  readonly at: string;
}

export interface WindowSummary {
  readonly id: string;
  readonly periods: readonly string[];
  readonly symbol_count: DecStr | string;
}

export interface TriggerPlanSummary {
  readonly schedules?: readonly ScheduleSummary[];
  readonly windows?: readonly WindowSummary[];
}

export interface TriggerCounters {
  readonly dispatched: DecStr | string;
  readonly missed_start: DecStr | string;
  readonly missed_late: DecStr | string;
  readonly halted: DecStr | string;
  readonly skipped_windows: DecStr | string;
  readonly max_delay_ms: DecStr | string;
  readonly clock_suspect: boolean;
  readonly last_callback?: string | null;
  readonly last_callback_ms?: DecStr | string | null;
}

/** Trigger kinds as shown to the operator (contract: fixed-time schedules and bar-close windows). */
export const TRIGGER_KIND_TEXT = Object.freeze({
  FIXED_TIME: '定点（交易所本地时间，每交易日至多一次）',
  BAR_CLOSE: 'K 线收盘窗口（同一边界的多周期合并回调）',
});

interface PlanRow {
  readonly key: string;
  readonly kind: keyof typeof TRIGGER_KIND_TEXT;
  readonly id: string;
  readonly when: string;
  readonly symbols: DecStr | string | null;
}

export function triggerPlanRows(plan: TriggerPlanSummary | null | undefined): PlanRow[] {
  const rows: PlanRow[] = [];
  for (const s of plan?.schedules ?? []) {
    rows.push({ key: `s:${s.id}`, kind: 'FIXED_TIME', id: s.id, when: s.at, symbols: null });
  }
  for (const w of plan?.windows ?? []) {
    rows.push({ key: `w:${w.id}`, kind: 'BAR_CLOSE', id: w.id, when: w.periods.join(' + '), symbols: w.symbol_count });
  }
  return rows;
}

const COUNTERS: readonly { readonly key: keyof TriggerCounters; readonly label: string; readonly warnIfPositive?: boolean }[] = [
  { key: 'dispatched', label: '已派发' },
  { key: 'missed_start', label: '错过（启动前已过）', warnIfPositive: true },
  { key: 'missed_late', label: '错过（超出最大延迟）', warnIfPositive: true },
  { key: 'halted', label: '因暂停/停牌中止', warnIfPositive: true },
  { key: 'skipped_windows', label: '跳过的收盘窗口', warnIfPositive: true },
  { key: 'max_delay_ms', label: '最大派发延迟 ms' },
];

export interface TriggerPlanPanelProps {
  readonly plan: TriggerPlanSummary | null | undefined;
  readonly counters: TriggerCounters | null | undefined;
  readonly planHash?: string | null | undefined;
  /** Where the plan comes from (defaults to the running session report). */
  readonly sourceText?: string;
  /** Empty-plan text when `plan` is absent. */
  readonly missingText?: string;
  /** Counters only exist for a running session; a pre-registration preview hides them. */
  readonly showCounters?: boolean;
}

/** Read-only trigger plan (from the running session) plus observational trigger counters. */
export function TriggerPlanPanel({
  plan,
  counters,
  planHash,
  sourceText = '触发计划只读，来自运行中会话上报',
  missingText = '当前视图不供给触发计划（策略会话未上报 plan_summary）。',
  showCounters = true,
}: TriggerPlanPanelProps) {
  const rows = triggerPlanRows(plan);
  return (
    <div className="flex flex-col gap-3" data-testid="trigger-plan">
      <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--fg-2)]">
        <span className="inline-flex items-center gap-1">
          <UiIcon icon={CalendarClock} size={14} />
          <span>{sourceText}</span>
        </span>
        <span>
          plan_hash <code className="font-mono">{planHash ? `${planHash.slice(0, 16)}…` : '—'}</code>
        </span>
        <span>今日已过的定点触发不补发</span>
      </div>

      {plan === null || plan === undefined ? (
        <p className="qp-empty-line m-0">{missingText}</p>
      ) : rows.length === 0 ? (
        <p className="qp-empty-line m-0">触发计划为空：该策略未声明定点或收盘窗口触发。</p>
      ) : (
        <div className="qp-table-wrap">
          <table className="qp-table" aria-label="触发计划">
            <thead>
              <tr>
                <th scope="col">类型</th>
                <th scope="col">触发 ID</th>
                <th scope="col">时间 / 周期</th>
                <th scope="col" className="is-num">
                  标的数
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.key} data-kind={r.kind}>
                  <td>
                    <span className="font-mono text-xs font-semibold">{r.kind}</span>
                    <span className="block text-xs text-[var(--fg-3)]">{TRIGGER_KIND_TEXT[r.kind]}</span>
                  </td>
                  <td className="font-mono">{r.id}</td>
                  <td className="font-mono">{r.when}</td>
                  <td className="is-num">{r.symbols === null ? '—' : <Num value={r.symbols} />}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {!showCounters ? null : counters === null || counters === undefined ? (
        <p className="qp-empty-line m-0">当前视图不供给触发计数（策略会话未上报 triggers）。</p>
      ) : (
        <dl className="m-0 grid grid-cols-[repeat(auto-fill,minmax(180px,1fr))] gap-x-4 gap-y-2" aria-label="触发计数">
          {COUNTERS.map((c) => {
            const v = counters[c.key] as DecStr | string;
            const warn = c.warnIfPositive === true && isDecStr(v) && cmpDec(v, '0') > 0;
            return (
              <div key={c.key} className="flex items-baseline justify-between gap-2 border-t border-[var(--line)] pt-1" data-counter={c.key}>
                <dt className="text-xs text-[var(--fg-2)]">{c.label}</dt>
                <dd className="m-0" data-warn={warn ? 'true' : undefined}>
                  {warn ? <StatusPill kind="WARN" text={v} /> : <Num value={v} />}
                </dd>
              </div>
            );
          })}
          <div className="flex items-baseline justify-between gap-2 border-t border-[var(--line)] pt-1" data-counter="clock_suspect">
            <dt className="text-xs text-[var(--fg-2)]">时钟</dt>
            <dd className="m-0">
              {counters.clock_suspect ? <StatusPill kind="WARN" text="时钟可疑" /> : <span className="text-xs">正常</span>}
            </dd>
          </div>
          <div className="flex items-baseline justify-between gap-2 border-t border-[var(--line)] pt-1" data-counter="last_callback">
            <dt className="inline-flex items-center gap-1 text-xs text-[var(--fg-2)]">
              <UiIcon icon={Clock3} size={14} />
              <span>最近回调</span>
            </dt>
            <dd className="m-0 font-mono text-xs">
              {counters.last_callback ?? '—'}
              {counters.last_callback_ms !== null && counters.last_callback_ms !== undefined ? (
                <>
                  {' · '}
                  <Num value={counters.last_callback_ms} /> ms
                </>
              ) : null}
            </dd>
          </div>
        </dl>
      )}
    </div>
  );
}
