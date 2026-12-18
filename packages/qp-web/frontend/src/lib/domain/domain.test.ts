import { describe, expect, it } from 'vitest';

import type { UsStr, VerStr } from '@/lib/num';
import type { StorageLike } from '@/lib/writes';
import type { StrategyCatalogItem } from '@/types/wire';
import {
  accountHref,
  buildResumeManualParams,
  canSubmitDeploy,
  canSubmitStart,
  canSubmitSwitch,
  CLI_STATUS,
  cliBarrierClose,
  cliResume,
  cliScopeArgs,
  cliShutdownVerify,
  computeParamsFingerprint,
  computeWizardFingerprint,
  confirmCheck,
  createWizardDraft,
  DATA_MODULE_HREF,
  dataSourceHref,
  deployExpect,
  editWizardArtifact,
  editWizardBook,
  editWizardParams,
  envKind,
  EXEC_LINK_STATE_LABELS,
  lastRunCandidates,
  loadWizardDraft,
  matchRoute,
  NAV,
  obsKind,
  PLACEHOLDER_KINDS,
  previewDeadline,
  previewExpired,
  reconcileRows,
  recordParamsChecked,
  recordValidated,
  runSerialRestore,
  saveWizardDraft,
  sectionOf,
  SOURCE_ID_RE,
  STATUS_KINDS,
  STRATEGY_NEW_HREF,
  strategyDeployHref,
  strategyHref,
  transitionStepTx,
  wizardDraftKey,
} from './index';

describe('lib/domain router', () => {
  it('matches all 8 route groups and disambiguates strategy id "new"', () => {
    const cases: [string, string, Record<string, string>][] = [
      ['/', 'overview', {}],
      ['/strategies', 'strategies', {}],
      ['/strategies/', 'strategies', {}],
      ['/strategies/new', 'strategy-new', {}],
      ['/strategies/alpha_1', 'strategy', { strategyId: 'alpha_1' }],
      ['/strategies/alpha_1/deploy', 'strategy-deploy', { strategyId: 'alpha_1' }],
      ['/accounts', 'accounts', {}],
      ['/accounts/acc_a', 'account', { accountId: 'acc_a' }],
      ['/orders', 'orders', {}],
      ['/modules', 'modules', {}],
      ['/modules/data', 'modules-data', {}],
      ['/modules/data/', 'modules-data', {}],
      ['/modules/data/sources/tickflow_cn', 'modules-data-source', { sourceId: 'tickflow_cn' }],
      ['/modules/data/sources/qmt/', 'modules-data-source', { sourceId: 'qmt' }],
      ['/modules/data/sources/%73im', 'modules-data-source', { sourceId: 'sim' }],
      ['/control', 'control', {}],
      ['/settings', 'settings', {}],
    ];
    for (const [path, name, params] of cases) {
      expect(matchRoute(path)).toEqual({ name, params });
    }
    expect(matchRoute('/strategies/@new')).toEqual({ name: 'strategy', params: { strategyId: 'new' } });
    expect(matchRoute('/strategies/@new/deploy')).toEqual({ name: 'strategy-deploy', params: { strategyId: 'new' } });
    expect(matchRoute('/strategies/new/deploy')).toEqual({ name: 'strategy-deploy', params: { strategyId: 'new' } });
    expect(matchRoute('/strategies/%6Eew')).toEqual({ name: 'strategy', params: { strategyId: 'new' } });
    expect(strategyHref('new')).toBe('/strategies/@new');
    expect(strategyDeployHref('new')).toBe('/strategies/@new/deploy');
    expect(STRATEGY_NEW_HREF).toBe('/strategies/new');
    expect(accountHref('acc_a')).toBe('/accounts/acc_a');
    expect(sectionOf('strategy-deploy')).toBe('strategies');
    expect(sectionOf('modules-data')).toBe('modules');
    expect(sectionOf('modules-data-source')).toBe('modules');
    expect(DATA_MODULE_HREF).toBe('/modules/data');
    expect(dataSourceHref('tickflow_cn')).toBe('/modules/data/sources/tickflow_cn');
    expect(sectionOf('not-found')).toBeNull();
    expect(NAV.map((n) => n.href)).toEqual(['/', '/strategies', '/orders', '/accounts', '/modules', '/control', '/settings']);
  });

  it('rejects invalid ids and unknown paths', () => {
    for (const p of [
      '/strategies/1abc',
      '/strategies/@',
      '/strategies/@@x',
      '/strategies/a/b',
      '/strategies/%E0%A4%A',
      `/strategies/${'a'.repeat(65)}`,
      '/accounts/ACC',
      '/modules/x',
      '/modules/data/x',
      '/modules/data/sources',
      '/modules/data/sources/',
      '/modules/data/sources//x',
      '/modules/data/sources/TickFlow',
      `/modules/data/sources/${'a'.repeat(33)}`,
      '/modules/data/sources/a%2Fb',
      '/modules/data/sources/%E0%A4%A',
      '/modules/data/sources/qmt/extra',
      '/api/meta',
      '/static/x.js',
      '/nope',
    ]) {
      expect(matchRoute(p).name).toBe('not-found');
    }
    expect(() => strategyHref('1bad')).toThrow(TypeError);
    expect(() => accountHref('Bad')).toThrow(TypeError);
    expect(() => dataSourceHref('a/b')).toThrow(TypeError);
    expect(SOURCE_ID_RE.test('tickflow_cn')).toBe(true);
    expect(SOURCE_ID_RE.test('Tickflow')).toBe(false);
  });
});

describe('lib/domain preview, restore, cas, cli, statusKinds, reconcileRows', () => {
  const pause = { pause_id: 'p-1', kind: 'MANUAL' as const, scope_key: 'GLOBAL', pause_ver: '2' as VerStr };
  const mkView = (over: Record<string, unknown> = {}) => ({
    pause,
    complete: true,
    evidence_digest: 'd'.repeat(64),
    paths: [
      { strategy_id: 's', book: 'main', may_trade: true },
      { strategy_id: 't', book: 'main', may_trade: false },
    ],
    strategies: [
      { strategy_id: 's', target: { book: 'main', abs_deadline_us: '9007199254740993000' as UsStr } },
      { strategy_id: 't', target: { book: 'main', abs_deadline_us: '5' as UsStr } },
    ],
    ...over,
  });
  const mkMeta = (over: Record<string, unknown> = {}) => ({
    web_instance: 'w',
    cache_epoch: '3' as VerStr,
    boot_seq: '7' as VerStr,
    stale: false,
    ...over,
  });

  it('resume-manual confirmCheck validates instance, epoch, boot, digest, match, pause fields, and deadline', () => {
    const base = {
      shown: { meta: mkMeta(), data: mkView() },
      pause,
      webNowUs: '1',
      instance: mkMeta(),
      ctx: { boot_seq: '7' as VerStr },
    };
    const ok = () => ({ status: 200, body: { meta: mkMeta(), view: mkView(), digest_ok: true, match: true } });
    expect(confirmCheck({ ...base, ...ok() })).toBeNull();
    expect(confirmCheck({ ...base, status: 503, body: null })).not.toBeNull();
    expect(confirmCheck({ ...base, status: 200, body: { ...ok().body, digest_ok: false } })).not.toBeNull();
    expect(confirmCheck({ ...base, status: 200, body: { ...ok().body, match: false } })).not.toBeNull();
    expect(confirmCheck({ ...base, status: 200, body: { ...ok().body, meta: mkMeta({ stale: true }) } })).not.toBeNull();
    expect(confirmCheck({ ...base, status: 200, body: { ...ok().body, view: mkView({ complete: false }) } })).not.toBeNull();
    expect(confirmCheck({ ...base, ...ok(), webNowUs: '9007199254740993000' })).toMatch(/到期/);

    expect(previewDeadline(mkView())).toBe('9007199254740993000');
    expect(previewExpired(mkView(), '9007199254740992999')).toBeNull();
    expect(previewExpired(mkView(), null)).toMatch(/时钟未知/);
    expect(Object.keys(buildResumeManualParams(pause, 'ok')).sort()).toEqual(['pause_id', 'pause_ver', 'reason']);
  });

  it('serial restore runs one at a time and stops at first failure; lastRunCandidates uses BigInt prevDec', async () => {
    const order: string[] = [];
    let inflight = 0;
    const rows = [{ strategy_id: 'a' }, { strategy_id: 'b' }, { strategy_id: 'c' }];
    const out = await runSerialRestore(rows, {
      start: async (r) => {
        inflight += 1;
        expect(inflight).toBe(1);
        order.push(r.strategy_id);
        return { ok: true, operation_id: `op-${r.strategy_id}` };
      },
      waitOperation: async (op) => {
        inflight -= 1;
        return op === 'op-b' ? 'FAILED' : 'SUCCEEDED';
      },
    });
    expect(order).toEqual(['a', 'b']);
    expect(out.map((r) => r.state)).toEqual(['SUCCEEDED', 'FAILED', 'SKIPPED']);

    const items = [
      { strategy_id: 'a', active_generation: '2' as VerStr, last_run: { boot_seq: '9007199254740992' as VerStr, generation: '2' as VerStr } },
      { strategy_id: 'b', active_generation: '3' as VerStr, last_run: { boot_seq: '9007199254740992' as VerStr, generation: '2' as VerStr } },
      { strategy_id: 'c', active_generation: null, last_run: { boot_seq: '9007199254740992' as VerStr, generation: '2' as VerStr } },
      { strategy_id: 'd', active_generation: '2' as VerStr, last_run: { boot_seq: '9007199254740991' as VerStr, generation: '2' as VerStr } },
    ];
    const r = lastRunCandidates(items, '9007199254740993');
    expect(r.candidates.map((x) => x.strategy_id)).toEqual(['a']);
    expect(r.excluded.map((x) => x.strategy_id)).toEqual(['b', 'c']);
  });

  it('deployExpect, cli templates, statusKinds, and reconcileRows preserve exact contracts', () => {
    const live = {
      state: 'LIVE' as const,
      data: {
        items: [{ strategy_id: 's', latest_generation: '4' as VerStr, active_generation: '3' as VerStr, book_ver: '9' as VerStr, last_run: null }],
      },
    };
    expect(deployExpect(live, 's')).toEqual({ block: null, latest: '4', active: '3', bookVer: '9' });
    expect(deployExpect(live, 'new_one')).toEqual({ block: null, latest: null, active: null, bookVer: null });
    expect(deployExpect({ state: 'STALE', data: live.data }, 's').block).not.toBeNull();

    expect(CLI_STATUS).toBe('qp admin status');
    expect(
      cliBarrierClose({ scope_level: 'ACCOUNT', account_id: 'acc_a', symbol: null, barrier_id: '11', state_ver: '3' }),
    ).toBe('qp admin barrier-close --account acc_a --barrier-id 11 --barrier-ver 3 --evidence "<evidence-file>" --reason "<reason>"');
    expect(
      cliBarrierClose({ scope_level: 'SYMBOL', account_id: 'acc_a', symbol: '600519.SH', barrier_id: '12', state_ver: '4' }),
    ).toBe('qp admin unfreeze --account acc_a --symbol 600519.SH --barrier-id 12 --barrier-ver 4 --evidence "<evidence-file>" --reason "<reason>"');
    expect(
      cliResume({ pause_id: 'p-2', pause_ver: '3', kind: 'SHUTDOWN', verify_audit_id: '77', scope_key: 'BOOK:alpha_1:main' }),
    ).toBe('qp admin resume --pause-id p-2 --pause-ver 3 --kind SHUTDOWN --verify-audit-id 77 --scope BOOK --target alpha_1:main --reason "<reason>"');
    expect(cliScopeArgs('GLOBAL')).toBe('--scope GLOBAL');
    expect(cliShutdownVerify({ pause_id: 'p-2', pause_ver: '3' })).toBe(
      'qp admin shutdown-verify --pause-id p-2 --pause-ver 3 --reason "<reason>"',
    );

    const defs = Object.values(STATUS_KINDS);
    expect(defs).toHaveLength(6);
    expect(new Set(defs.map((d) => d.glyph)).size).toBe(6);
    expect(obsKind('OK')).toBe('OK');
    expect(obsKind('nope')).toBe('UNOBSERVED');
    expect(Object.keys(PLACEHOLDER_KINDS)).toHaveLength(4);
    expect(Object.keys(EXEC_LINK_STATE_LABELS)).toHaveLength(6);
    expect(envKind('PROD')).toBe('prod');
    expect(envKind('sim')).toBe('sim');
    expect(envKind('uat')).toBe('other');

    // reconcileRows preserves unchanged row object identity
    const prev = [
      { id: '1', v: '10' },
      { id: '2', v: '20' },
    ];
    const sameNext = reconcileRows(prev, [{ id: '1', v: '10' }, { id: '2', v: '20' }], (r) => r.id);
    expect(sameNext).toBe(prev);

    const partialNext = reconcileRows(prev, [{ id: '1', v: '10' }, { id: '2', v: '21' }], (r) => r.id);
    expect(partialNext).not.toBe(prev);
    expect(partialNext[0]).toBe(prev[0]); // reused reference!
    expect(partialNext[1]).not.toBe(prev[1]);
  });
});

describe('lib/domain wizard.ts FSM (§4.7)', () => {
  function memStorage(): StorageLike {
    const m = new Map<string, string>();
    return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => { m.set(k, v); }, removeItem: (k) => { m.delete(k); } };
  }

  it('isolates draft key, invalidates downstream fingerprints on upstream edits, and gates steps ⑥⑦⑧', async () => {
    const key = wizardDraftKey('create', null, 'a'.repeat(32), '105');
    expect(key).toBe(`qp.web.wizard.v1:create:new:${'a'.repeat(32)}:105`);

    let draft = createWizardDraft('create', 'alpha_1');
    draft = editWizardArtifact(draft, {
      wheel: 'alpha-1.0.whl',
      wheelSha256: 'e'.repeat(64),
      entryPoint: 'alpha:run',
      envId: 'f'.repeat(64),
    });

    const pFp = await computeParamsFingerprint(draft);
    const vFp = await computeWizardFingerprint(draft);
    draft = recordParamsChecked(draft, pFp);
    draft = recordValidated(draft, vFp);
    expect(canSubmitDeploy(draft, vFp)).toBe(true);

    // Editing bookText invalidates validation only (keeps paramsCheckedFingerprint)
    const afterBook = editWizardBook(draft, '{"legs":2}');
    expect(afterBook.paramsCheckedFingerprint).toBe(pFp);
    expect(afterBook.validatedFingerprint).toBeNull();
    expect(canSubmitDeploy(afterBook, await computeWizardFingerprint(afterBook))).toBe(false);

    // Editing paramsText invalidates both params and validation
    const afterParams = editWizardParams(draft, '{"k":1}');
    expect(afterParams.paramsCheckedFingerprint).toBeNull();
    expect(afterParams.validatedFingerprint).toBeNull();

    // Editing wheel/env invalidates both
    const afterWheel = editWizardArtifact(draft, { wheel: 'alpha-2.0.whl' });
    expect(afterWheel.paramsCheckedFingerprint).toBeNull();
    expect(afterWheel.validatedFingerprint).toBeNull();

    // Step ⑥ deploy: IDLE -> CONFIRMING -> IN_FLIGHT -> EXECUTED (permanently read-only!)
    draft = transitionStepTx(draft, 'deploy', { state: 'CONFIRMING', requestKey: 'web.d1' });
    draft = transitionStepTx(draft, 'deploy', { state: 'IN_FLIGHT' });
    draft = transitionStepTx(draft, 'deploy', { state: 'EXECUTED', generation: '5' as VerStr });
    expect(canSubmitDeploy(draft, vFp)).toBe(false);
    expect(() => transitionStepTx(draft, 'deploy', { state: 'IDLE' })).toThrow(/illegal transition/);

    // Step ⑦ switch unlocks only when generation '5' appears in a LIVE strategy_catalog
    const catItem: StrategyCatalogItem = {
      strategy_id: 'alpha_1',
      active_generation: '4' as VerStr,
      latest_generation: '5' as VerStr,
      last_run: null,
    };
    expect(canSubmitSwitch(draft, catItem, false)).toBe(false);
    expect(canSubmitSwitch(draft, { ...catItem, latest_generation: '4' as VerStr }, true)).toBe(false);
    expect(canSubmitSwitch(draft, catItem, true)).toBe(true);

    // UNKNOWN locks original requestKey and cannot re-enter CONFIRMING until receipt resolves
    draft = transitionStepTx(draft, 'switch', { state: 'CONFIRMING', requestKey: 'web.sw1' });
    draft = transitionStepTx(draft, 'switch', { state: 'IN_FLIGHT' });
    draft = transitionStepTx(draft, 'switch', { state: 'UNKNOWN' });
    expect(canSubmitSwitch(draft, catItem, true)).toBe(false);
    expect(() => transitionStepTx(draft, 'switch', { state: 'CONFIRMING', requestKey: 'web.sw2' })).toThrow(
      /illegal transition/,
    );
    expect(() => transitionStepTx(draft, 'switch', { state: 'EXECUTED', requestKey: 'web.other' })).toThrow(
      /UNKNOWN locked/,
    );
    draft = transitionStepTx(draft, 'switch', { state: 'EXECUTED' });
    expect(canSubmitStart(draft)).toBe(true);
  });

  it('restoring persisted wizard draft never auto-submits and downgrades CONFIRMING / IN_FLIGHT safely', () => {
    const storage = memStorage();
    const key = wizardDraftKey('deploy', 'alpha_1', 'a'.repeat(32), '105');
    let draft = createWizardDraft('deploy', 'alpha_1');
    draft = transitionStepTx(draft, 'deploy', { state: 'CONFIRMING', requestKey: 'web.c1' });
    draft = transitionStepTx(draft, 'switch', { state: 'CONFIRMING', requestKey: 'web.f1' });
    draft = transitionStepTx(draft, 'switch', { state: 'IN_FLIGHT' });
    saveWizardDraft(key, draft, storage);

    const loaded = loadWizardDraft(key, storage);
    expect(loaded).not.toBeNull();
    if (!loaded) throw new Error('expected loaded draft');
    expect(loaded.autoSubmit).toBe(false);
    expect(loaded.draft.stepTx.deploy.state).toBe('IDLE');
    expect(loaded.draft.stepTx.deploy.requestKey).toBeNull();
    expect(loaded.draft.stepTx.switch.state).toBe('UNKNOWN');
    expect(loaded.draft.stepTx.switch.requestKey).toBe('web.f1');
  });
});
