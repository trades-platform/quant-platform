// Compare-and-set expectations for strategy registration/activation, read from the current strategy_catalog view.

/** `{block, latest, active, bookVer}` for strategy `sid` from a strategy_catalog view result `{state, data}`. */
export function deployExpect(catalog, sid) {
  if (!catalog || catalog.state !== 'LIVE' || !catalog.data) {
    return { block: '策略目录未加载或已过期：等待最新版本号', latest: null, active: null, bookVer: null };
  }
  const item = (catalog.data.items ?? []).find((c) => c.strategy_id === sid) ?? null;
  if (item === null) return { block: null, latest: null, active: null, bookVer: null };
  return { block: null, latest: item.latest_generation, active: item.active_generation, bookVer: item.book_ver };
}
