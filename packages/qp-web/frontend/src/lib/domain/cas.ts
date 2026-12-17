// Compare-and-set expectations for strategy registration/activation from live strategy_catalog.

import type { VerStr } from '@/lib/num';
import type { StrategyCatalogData } from '@/types/wire';

export interface CatalogViewLike {
  readonly state?: 'LIVE' | 'STALE' | 'NOT_LOADED' | 'ERROR';
  readonly status?: 'ready' | 'stale' | 'loading' | 'subs-clipped' | 'error';
  readonly stale?: boolean;
  readonly data?: StrategyCatalogData | undefined;
}

export interface DeployExpectation {
  readonly block: string | null;
  readonly latest: VerStr | null;
  readonly active: VerStr | null;
  readonly bookVer: VerStr | null;
}

function isCatalogLive(catalog: CatalogViewLike | null | undefined): boolean {
  if (!catalog || !catalog.data) return false;
  if (catalog.state !== undefined) return catalog.state === 'LIVE';
  return catalog.status === 'ready' && catalog.stale !== true;
}

/** `{ block, latest, active, bookVer }` for strategy `sid` from a strategy_catalog view. */
export function deployExpect(
  catalog: CatalogViewLike | null | undefined,
  sid: string,
): DeployExpectation {
  if (!isCatalogLive(catalog) || !catalog?.data) {
    return {
      block: '策略目录未加载或已过期：等待最新版本号',
      latest: null,
      active: null,
      bookVer: null,
    };
  }
  const item = (catalog.data.items ?? []).find((c) => c.strategy_id === sid) ?? null;
  if (item === null) return { block: null, latest: null, active: null, bookVer: null };
  return {
    block: null,
    latest: item.latest_generation ?? null,
    active: item.active_generation ?? null,
    bookVer: item.book_ver ?? null,
  };
}
