// Client router for the 8 route groups. Pure path matching plus the single
// link builders; components must never hand-build /strategies/... paths.
//
// "new" is a valid StrategyId, so:
//   /strategies/new                -> creation wizard
//   /strategies/@<id>[/deploy]      -> strategy <id> (unambiguous alias, any id)
//   /strategies/<id>[/deploy]       -> strategy <id>
//   /strategies/new/deploy          -> deploy page of strategy "new"

export const STRATEGY_ID_RE = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/;
export const ACCOUNT_ID_RE = /^[a-z0-9_]{1,32}$/;

export const NAV = Object.freeze([
  Object.freeze({ route: 'overview', href: '/', label: '总览', glyph: '◫' }),
  Object.freeze({ route: 'strategies', href: '/strategies', label: '策略', glyph: '◇' }),
  Object.freeze({ route: 'orders', href: '/orders', label: '订单', glyph: '≡' }),
  Object.freeze({ route: 'accounts', href: '/accounts', label: '账户', glyph: '▤' }),
  Object.freeze({ route: 'modules', href: '/modules', label: '内部模块', glyph: '⚙' }),
  Object.freeze({ route: 'control', href: '/control', label: '运维', glyph: '⏻' }),
]);

const SECTION_OF = Object.freeze({
  overview: 'overview',
  strategies: 'strategies',
  'strategy-new': 'strategies',
  strategy: 'strategies',
  'strategy-deploy': 'strategies',
  accounts: 'accounts',
  account: 'accounts',
  orders: 'orders',
  modules: 'modules',
  control: 'control',
  'not-found': null,
});

export function sectionOf(routeName) {
  return SECTION_OF[routeName] ?? null;
}

function decodeSegment(seg) {
  try {
    return decodeURIComponent(seg);
  } catch {
    return null;
  }
}

const notFound = (path) => ({ name: 'not-found', params: { path } });

/** Match a pathname (no query) to {name, params}. Unknown or malformed -> not-found. */
export function matchRoute(pathname) {
  let path = typeof pathname === 'string' && pathname.startsWith('/') ? pathname : '/';
  if (path.length > 1 && path.endsWith('/')) path = path.slice(0, -1);
  if (path.startsWith('/api/') || path === '/api' || path.startsWith('/static/') || path === '/static') {
    return notFound(path);
  }
  const segs = path === '/' ? [] : path.slice(1).split('/');
  const [head, ...rest] = segs;

  if (segs.length === 0) return { name: 'overview', params: {} };
  if (head === 'orders' && rest.length === 0) return { name: 'orders', params: {} };
  if (head === 'modules' && rest.length === 0) return { name: 'modules', params: {} };
  if (head === 'control' && rest.length === 0) return { name: 'control', params: {} };

  if (head === 'accounts') {
    if (rest.length === 0) return { name: 'accounts', params: {} };
    if (rest.length === 1) {
      const id = decodeSegment(rest[0]);
      if (id !== null && ACCOUNT_ID_RE.test(id)) return { name: 'account', params: { accountId: id } };
    }
    return notFound(path);
  }

  if (head === 'strategies') {
    if (rest.length === 0) return { name: 'strategies', params: {} };
    const raw = decodeSegment(rest[0]);
    if (raw === null) return notFound(path);
    if (rest.length === 1 && raw === 'new' && rest[0] === 'new') return { name: 'strategy-new', params: {} };
    const id = raw.startsWith('@') ? raw.slice(1) : raw;
    if (!STRATEGY_ID_RE.test(id)) return notFound(path);
    if (rest.length === 1) return { name: 'strategy', params: { strategyId: id } };
    if (rest.length === 2 && rest[1] === 'deploy') return { name: 'strategy-deploy', params: { strategyId: id } };
    return notFound(path);
  }

  return notFound(path);
}

function requireStrategyId(id) {
  if (!STRATEGY_ID_RE.test(id)) throw new TypeError(`invalid strategy id: ${id}`);
}

export function strategyHref(id) {
  requireStrategyId(id);
  return id === 'new' ? '/strategies/@new' : `/strategies/${encodeURIComponent(id)}`;
}

export function strategyDeployHref(id) {
  return `${strategyHref(id)}/deploy`;
}

export function accountHref(id) {
  if (!ACCOUNT_ID_RE.test(id)) throw new TypeError(`invalid account id: ${id}`);
  return `/accounts/${encodeURIComponent(id)}`;
}

export const STRATEGY_NEW_HREF = '/strategies/new';
