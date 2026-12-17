import { describe, expect, it } from 'vitest';

import {
  applyDensity,
  applyTheme,
  DEFAULT_DENSITY,
  DEFAULT_THEME,
  DENSITY_KEY,
  normalizeDensity,
  normalizeTheme,
  readStoredDensity,
  readStoredTheme,
  THEME_KEY,
} from './theme';

describe('lib/theme', () => {
  it('normalizes dual-theme ids and density ids, migrating legacy ids to warm-paper', () => {
    expect(normalizeTheme('warm-charcoal')).toBe('warm-charcoal');
    expect(normalizeTheme('warm-paper')).toBe('warm-paper');
    for (const legacy of ['dark', 'light', 'warm-minimal', 'porcelain-slate', '', null, undefined]) {
      expect(normalizeTheme(legacy)).toBe(DEFAULT_THEME);
    }
    expect(normalizeDensity('compact')).toBe('compact');
    expect(normalizeDensity('huge')).toBe(DEFAULT_DENSITY);
  });

  it('persists and reads theme and density through localStorage and html attributes', () => {
    globalThis.localStorage.clear();
    expect(applyTheme('warm-charcoal')).toBe('warm-charcoal');
    expect(globalThis.document.documentElement.getAttribute('data-theme')).toBe('warm-charcoal');
    expect(globalThis.localStorage.getItem(THEME_KEY)).toBe('warm-charcoal');
    expect(readStoredTheme()).toBe('warm-charcoal');

    expect(applyDensity('compact')).toBe('compact');
    expect(globalThis.document.documentElement.getAttribute('data-density')).toBe('compact');
    expect(globalThis.localStorage.getItem(DENSITY_KEY)).toBe('compact');
    expect(readStoredDensity()).toBe('compact');
  });
});
