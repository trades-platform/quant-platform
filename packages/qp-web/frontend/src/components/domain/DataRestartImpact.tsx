// What restarting qp-data does to its subscribers, shown in every data-restart confirmation (the plain restart and the
// config-apply step). The subscriber list comes from the live `data_subscribers` view.

import type { DataSubscribersData } from '@/types/wire';

/** qp-web's own read-only inspector connections (`qp-web-…`): listed apart from strategies. */
export const WEB_INSPECTOR_PREFIX = 'qp-web-';
const LIST_MAX = 8;

export function DataRestartImpact({
  items,
  more,
  stale,
  note = null,
}: {
  /** null: the subscriber view is not available (count unknown). */
  items: DataSubscribersData['items'] | null;
  /** The view holds only its first page. */
  more: boolean;
  stale: boolean;
  note?: string | null;
}) {
  const count = items === null ? '未知' : `${items.length}${more ? '+' : ''}`;
  const strategies = (items ?? []).filter((s) => !s.strategy_id.startsWith(WEB_INSPECTOR_PREFIX)).map((s) => s.strategy_id);
  const inspectors = (items ?? []).length - strategies.length;
  return (
    <div className="flex flex-col gap-1 text-[13px] leading-5 text-[var(--fg-2)]" data-testid="data-restart-impact">
      <p className="m-0">
        当前数据订阅者（策略连接）：<strong data-testid="data-subscribers-count">{count}</strong>
        {stale && items !== null ? '（最近已知，订阅者视图已过期）' : ''}
        {note ?? ''}
      </p>
      {strategies.length > 0 ? (
        <p className="m-0" data-testid="data-subscribers-list">
          将断开：
          {strategies.slice(0, LIST_MAX).map((id, i) => (
            <span key={id}>
              {i > 0 ? '、' : ''}
              <code>{id}</code>
            </span>
          ))}
          {strategies.length > LIST_MAX ? ` 等 ${strategies.length} 个策略` : ''}
          {more ? '（仅首页，另有未展开的订阅者）' : ''}
        </p>
      ) : null}
      {inspectors > 0 ? <p className="m-0">其中 {inspectors} 个是 qp-web 的检视短连接（Web 检视），不受影响。</p> : null}
      <p className="m-0">qp-data 在 M1 全内存运行，重启会：</p>
      <ul className="m-0 list-disc pl-5">
        <li>清空当日 Live(D) 与全部 HistoryStore（内存缓存全部重置）；</li>
        <li>断开全部策略数据连接并下发 GAP，策略需按 GAP 语义自恢复；</li>
        <li>中断进行中的 /api/data/bars 查询与检视；重启后首批查询冷启动读穿行情源。</li>
      </ul>
    </div>
  );
}
