export type ThemeId = 'warm-paper' | 'warm-charcoal';
export type DensityId = 'standard' | 'compact';

export const THEME_KEY = 'qp.web.theme';
export const DENSITY_KEY = 'qp.web.density';
export const DEFAULT_THEME: ThemeId = 'warm-paper';
export const DEFAULT_DENSITY: DensityId = 'standard';

export function normalizeTheme(value: string | null | undefined): ThemeId {
  return value === 'warm-charcoal' ? 'warm-charcoal' : DEFAULT_THEME;
}

export function normalizeDensity(value: string | null | undefined): DensityId {
  return value === 'compact' ? 'compact' : DEFAULT_DENSITY;
}

export function readStoredTheme(): ThemeId {
  try {
    return normalizeTheme(globalThis.localStorage?.getItem(THEME_KEY));
  } catch {
    return DEFAULT_THEME;
  }
}

export function readStoredDensity(): DensityId {
  try {
    return normalizeDensity(globalThis.localStorage?.getItem(DENSITY_KEY));
  } catch {
    return DEFAULT_DENSITY;
  }
}

export function applyTheme(id: ThemeId, persist = true): ThemeId {
  const next = normalizeTheme(id);
  globalThis.document?.documentElement.setAttribute('data-theme', next);
  if (persist) {
    try {
      globalThis.localStorage?.setItem(THEME_KEY, next);
    } catch {
      /* storage unavailable */
    }
  }
  return next;
}

export function applyDensity(id: DensityId, persist = true): DensityId {
  const next = normalizeDensity(id);
  globalThis.document?.documentElement.setAttribute('data-density', next);
  if (persist) {
    try {
      globalThis.localStorage?.setItem(DENSITY_KEY, next);
    } catch {
      /* storage unavailable */
    }
  }
  return next;
}

export function subscribeThemeStorage(onTheme: (t: ThemeId) => void, onDensity: (d: DensityId) => void): () => void {
  const handler = (evt: StorageEvent) => {
    if (evt.key === THEME_KEY) onTheme(applyTheme(normalizeTheme(evt.newValue), false));
    if (evt.key === DENSITY_KEY) onDensity(applyDensity(normalizeDensity(evt.newValue), false));
  };
  globalThis.addEventListener?.('storage', handler);
  return () => globalThis.removeEventListener?.('storage', handler);
}
