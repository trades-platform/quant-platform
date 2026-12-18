// @vitest-environment node
import { ESLint } from 'eslint';
import { beforeAll, describe, expect, it } from 'vitest';

// Lints snippets as if they lived at the given paths, so the per-directory fences in eslint.config.js apply.
let eslint: ESLint;

async function ruleHits(filePath: string, code: string, ruleId: string): Promise<number> {
  const [result] = await eslint.lintText(code, { filePath });
  return (result?.messages ?? []).filter((m) => m.ruleId === ruleId).length;
}

const imports = (filePath: string, code: string) => ruleHits(filePath, code, 'no-restricted-imports');
const syntax = (filePath: string, code: string) => ruleHits(filePath, code, 'no-restricted-syntax');

describe('eslint layer and numeric fences', () => {
  beforeAll(() => {
    eslint = new ESLint({ cwd: process.cwd() });
  });

  it('layer fences also catch parent-relative imports', async () => {
    expect(await imports('src/lib/realtime/probe.ts', "export { Button } from '../../components/ui/Button';\n")).toBe(1);
    expect(await imports('src/lib/probe.ts', "export { useLink } from '../hooks/useRealtime';\n")).toBe(1);
    expect(await imports('src/components/ui/Probe.tsx', "export { ScopeBadge } from '../domain/ScopeBadge';\n")).toBe(1);
    expect(await imports('src/components/domain/Probe.tsx', "export { AppShell } from '../../app/AppShell';\n")).toBe(1);
    expect(await imports('src/features/overview/Probe.tsx', "export { LastRunPanel } from '../strategies/LastRunPanel';\n")).toBe(1);
    expect(await imports('src/hooks/probe.ts', "export { Dialog } from '../components/ui/Dialog';\n")).toBe(1);
    expect(await imports('src/app/Probe.tsx', "export { Button } from '../components/ui/Button';\n")).toBe(1);
  }, 30_000);

  it('still allows same-directory imports, lib-internal ../ imports and the @/ alias where the layers permit', async () => {
    expect(await imports('src/lib/time/probe.ts', "export { toBig } from '../num/dec';\n")).toBe(0);
    expect(await imports('src/components/domain/Probe.tsx', "export { ScopeBadge } from './ScopeBadge';\n")).toBe(0);
    expect(await imports('src/components/domain/Probe.tsx', "export { Button } from '@/components/ui/Button';\n")).toBe(0);
    expect(await imports('src/features/overview/Probe.tsx', "export { useLink } from '@/hooks/useRealtime';\n")).toBe(0);
  }, 30_000);

  it('the numeric fence catches globalThis/window-qualified Number, parseFloat, Number.parseInt and Math', async () => {
    const code = [
      "export const a = globalThis.Number('1');",
      "export const b = window.parseFloat('1.5');",
      "export const c = globalThis.Number.parseInt('7', 10);",
      'export const d = window.Math.round(1.2);',
      "export const e = self.BigInt('3');",
      '',
    ].join('\n');
    expect(await syntax('src/features/overview/probe.ts', code)).toBe(5);
    expect(await syntax('src/lib/num/probe.ts', code)).toBe(0);
    expect(await syntax('src/features/overview/probe.ts', "export const ok = globalThis.Number;\n")).toBe(0);
  }, 30_000);
});
