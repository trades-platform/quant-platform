// @vitest-environment node
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { Script } from 'node:vm';

import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';

const SCRIPT = readFileSync(fileURLToPath(new URL('../../public/theme-init.js', import.meta.url)), 'utf8');

function boot(stored: Record<string, string>, opts: { storageThrows?: boolean; prefersDark?: boolean } = {}) {
  const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', { runScripts: 'outside-only', url: 'http://127.0.0.1:8780/' });
  const win = dom.window;
  for (const [k, v] of Object.entries(stored)) win.localStorage.setItem(k, v);
  if (opts.storageThrows) {
    Object.defineProperty(win, 'localStorage', { get: () => { throw new Error('denied'); } });
  }
  win.matchMedia = () => ({ matches: opts.prefersDark ?? false }) as MediaQueryList;
  new Script(SCRIPT).runInContext(dom.getInternalVMContext());
  return win.document.documentElement;
}

describe('theme-init.js', () => {
  it('defaults to the light theme and standard density', () => {
    const root = boot({});
    expect(root.getAttribute('data-theme')).toBe('warm-paper');
    expect(root.getAttribute('data-density')).toBe('standard');
  });

  it('applies the stored dark theme and compact density', () => {
    const root = boot({ 'qp.web.theme': 'warm-charcoal', 'qp.web.density': 'compact' });
    expect(root.getAttribute('data-theme')).toBe('warm-charcoal');
    expect(root.getAttribute('data-density')).toBe('compact');
  });

  it('maps legacy or unknown theme ids to the light theme', () => {
    for (const legacy of ['warm-minimal', 'porcelain-slate', 'dark', 'ember-slate']) {
      expect(boot({ 'qp.web.theme': legacy }).getAttribute('data-theme')).toBe('warm-paper');
    }
  });

  it('never follows the OS dark preference', () => {
    expect(boot({}, { prefersDark: true }).getAttribute('data-theme')).toBe('warm-paper');
  });

  it('survives unavailable storage', () => {
    expect(boot({}, { storageThrows: true }).getAttribute('data-theme')).toBe('warm-paper');
  });
});
