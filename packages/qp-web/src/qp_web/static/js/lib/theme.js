// Theme Registry and density preference. data-theme / data-density are only
// ever written on <html> (Pico re-declares data: icons on any [data-theme=light]
// element, so no other element may carry data-theme).

export const THEMES = Object.freeze([
  Object.freeze({ id: 'warm-minimal', name: '暖米极简工作台' }),
  Object.freeze({ id: 'warm-charcoal', name: '暖米哑光炭墨顶栏' }),
  Object.freeze({ id: 'porcelain-slate', name: '冷瓷靛蓝工作台' }),
  Object.freeze({ id: 'warm-oat-gold', name: '暖燕麦金工作台' }),
]);
export const DEFAULT_THEME = 'warm-minimal';
export const THEME_KEY = 'qp.web.theme';

export const DENSITIES = Object.freeze(['compact', 'standard', 'comfortable']);
export const DEFAULT_DENSITY = 'standard';
export const DENSITY_KEY = 'qp.web.density';

export function isTheme(id) {
  return THEMES.some((t) => t.id === id);
}

export function normalizeTheme(id) {
  return isTheme(id) ? id : DEFAULT_THEME;
}

export function normalizeDensity(d) {
  return DENSITIES.includes(d) ? d : DEFAULT_DENSITY;
}

function readPref(storage, key) {
  try {
    return storage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

function writePref(storage, key, value) {
  try {
    storage?.setItem(key, value);
  } catch {
    // Private mode or quota: the preference only lasts for this page.
  }
}

export function storedTheme(storage = globalThis.localStorage) {
  return normalizeTheme(readPref(storage, THEME_KEY));
}

export function storedDensity(storage = globalThis.localStorage) {
  return normalizeDensity(readPref(storage, DENSITY_KEY));
}

export function applyTheme(id, { root = globalThis.document?.documentElement, storage = globalThis.localStorage, persist = true } = {}) {
  const v = normalizeTheme(id);
  root?.setAttribute('data-theme', v);
  if (persist) writePref(storage, THEME_KEY, v);
  return v;
}

export function applyDensity(d, { root = globalThis.document?.documentElement, storage = globalThis.localStorage, persist = true } = {}) {
  const v = normalizeDensity(d);
  root?.setAttribute('data-density', v);
  if (persist) writePref(storage, DENSITY_KEY, v);
  return v;
}

/** Keep every open tab on the same preference (storage events fire in other tabs). */
export function syncAcrossTabs(target = globalThis) {
  target.addEventListener?.('storage', (e) => {
    if (e.key === THEME_KEY) applyTheme(e.newValue, { persist: false });
    if (e.key === DENSITY_KEY) applyDensity(e.newValue, { persist: false });
  });
}
