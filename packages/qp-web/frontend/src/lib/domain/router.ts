// Client router for the 9 route groups. Pure path matching + canonical link builders;
// components must never hand-build /strategies/... or /accounts/... URLs.
//
// "new" is a valid StrategyId, so:
//   /strategies/new                 -> creation wizard
//   /strategies/@<id>[/deploy]       -> strategy <id> (unambiguous alias, any id)
//   /strategies/<id>[/deploy]        -> strategy <id>
//   /strategies/new/deploy           -> deploy page of strategy "new"

export const STRATEGY_ID_RE = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/;
export const ACCOUNT_ID_RE = /^[a-z0-9_]{1,32}$/;
/** qp-data source ids (= qp_contracts.ids.SOURCE_ID_PATTERN). */
export const SOURCE_ID_RE = /^[a-z0-9_]{1,32}$/;

export type NavSection = 'overview' | 'strategies' | 'orders' | 'accounts' | 'modules' | 'control' | 'settings';

export type RouteName =
  | 'overview'
  | 'strategies'
  | 'strategy-new'
  | 'strategy'
  | 'strategy-deploy'
  | 'accounts'
  | 'account'
  | 'orders'
  | 'modules'
  | 'modules-data'
  | 'modules-data-source'
  | 'control'
  | 'settings'
  | 'not-found';

export interface NavItemDef {
  readonly route: NavSection;
  readonly href: string;
  readonly label: string;
  readonly glyph: string;
}

export const NAV: readonly NavItemDef[] = Object.freeze([
  Object.freeze({ route: 'overview', href: '/', label: '总览', glyph: '◫' }),
  Object.freeze({ route: 'strategies', href: '/strategies', label: '策略', glyph: '◇' }),
  Object.freeze({ route: 'orders', href: '/orders', label: '订单', glyph: '≡' }),
  Object.freeze({ route: 'accounts', href: '/accounts', label: '账户', glyph: '▤' }),
  Object.freeze({ route: 'modules', href: '/modules', label: '内部模块', glyph: '⚙' }),
  Object.freeze({ route: 'control', href: '/control', label: '运维', glyph: '⏻' }),
  Object.freeze({ route: 'settings', href: '/settings', label: '平台配置', glyph: '☰' }),
]);

const SECTION_OF: Readonly<Record<RouteName, NavSection | null>> = Object.freeze({
  overview: 'overview',
  strategies: 'strategies',
  'strategy-new': 'strategies',
  strategy: 'strategies',
  'strategy-deploy': 'strategies',
  accounts: 'accounts',
  account: 'accounts',
  orders: 'orders',
  modules: 'modules',
  'modules-data': 'modules',
  'modules-data-source': 'modules',
  control: 'control',
  settings: 'settings',
  'not-found': null,
});

export function sectionOf(routeName: RouteName | string): NavSection | null {
  return (SECTION_OF as Readonly<Record<string, NavSection | null>>)[routeName] ?? null;
}

export type RouteMatch =
  | { readonly name: 'overview'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'strategies'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'strategy-new'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'strategy'; readonly params: { readonly strategyId: string } }
  | { readonly name: 'strategy-deploy'; readonly params: { readonly strategyId: string } }
  | { readonly name: 'accounts'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'account'; readonly params: { readonly accountId: string } }
  | { readonly name: 'orders'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'modules'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'modules-data'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'modules-data-source'; readonly params: { readonly sourceId: string } }
  | { readonly name: 'control'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'settings'; readonly params: Readonly<Record<string, never>> }
  | { readonly name: 'not-found'; readonly params: { readonly path: string } };

function decodeSegment(seg: string): string | null {
  try {
    return decodeURIComponent(seg);
  } catch {
    return null;
  }
}

const notFound = (path: string): RouteMatch => ({ name: 'not-found', params: { path } });

/** Match a pathname (no query) to `{ name, params }`. Unknown or malformed -> `not-found`. */
export function matchRoute(pathname: string): RouteMatch {
  let path = typeof pathname === 'string' && pathname.startsWith('/') ? pathname : '/';
  if (path.length > 1 && path.endsWith('/')) path = path.slice(0, -1);
  if (path.startsWith('/api/') || path === '/api' || path.startsWith('/static/') || path === '/static') {
    return notFound(path);
  }
  const segs = path === '/' ? [] : path.slice(1).split('/');
  const head = segs[0];
  const rest = segs.slice(1);

  if (segs.length === 0) return { name: 'overview', params: {} };
  if (head === 'orders' && rest.length === 0) return { name: 'orders', params: {} };
  if (head === 'control' && rest.length === 0) return { name: 'control', params: {} };
  if (head === 'settings' && rest.length === 0) return { name: 'settings', params: {} };

  if (head === 'modules') {
    if (rest.length === 0) return { name: 'modules', params: {} };
    if (rest[0] !== 'data') return notFound(path);
    if (rest.length === 1) return { name: 'modules-data', params: {} };
    if (rest.length === 3 && rest[1] === 'sources' && rest[2] !== undefined) {
      const id = decodeSegment(rest[2]);
      if (id !== null && SOURCE_ID_RE.test(id)) return { name: 'modules-data-source', params: { sourceId: id } };
    }
    return notFound(path);
  }

  if (head === 'accounts') {
    if (rest.length === 0) return { name: 'accounts', params: {} };
    if (rest.length === 1 && rest[0] !== undefined) {
      const id = decodeSegment(rest[0]);
      if (id !== null && ACCOUNT_ID_RE.test(id)) return { name: 'account', params: { accountId: id } };
    }
    return notFound(path);
  }

  if (head === 'strategies') {
    if (rest.length === 0) return { name: 'strategies', params: {} };
    const first = rest[0];
    if (first === undefined) return notFound(path);
    const raw = decodeSegment(first);
    if (raw === null) return notFound(path);
    if (rest.length === 1 && raw === 'new' && first === 'new') {
      return { name: 'strategy-new', params: {} };
    }
    const id = raw.startsWith('@') ? raw.slice(1) : raw;
    if (!STRATEGY_ID_RE.test(id)) return notFound(path);
    if (rest.length === 1) return { name: 'strategy', params: { strategyId: id } };
    if (rest.length === 2 && rest[1] === 'deploy') {
      return { name: 'strategy-deploy', params: { strategyId: id } };
    }
    return notFound(path);
  }

  return notFound(path);
}

function requireStrategyId(id: string): void {
  if (!STRATEGY_ID_RE.test(id)) throw new TypeError(`invalid strategy id: ${id}`);
}

export function strategyHref(id: string): string {
  requireStrategyId(id);
  return id === 'new' ? '/strategies/@new' : `/strategies/${encodeURIComponent(id)}`;
}

export function strategyDeployHref(id: string): string {
  return `${strategyHref(id)}/deploy`;
}

export function accountHref(id: string): string {
  if (!ACCOUNT_ID_RE.test(id)) throw new TypeError(`invalid account id: ${id}`);
  return `/accounts/${encodeURIComponent(id)}`;
}

export const STRATEGY_NEW_HREF = '/strategies/new';

export const DATA_MODULE_HREF = '/modules/data';

/** Callers render a link only after `SOURCE_ID_RE.test(id)`; an invalid id here is a programming error. */
export function dataSourceHref(id: string): string {
  if (!SOURCE_ID_RE.test(id)) throw new TypeError(`invalid source id: ${id}`);
  return `${DATA_MODULE_HREF}/sources/${encodeURIComponent(id)}`;
}
