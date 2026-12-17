import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import type { FetchLike } from '@/lib/api';
import {
  computeParamsFingerprint,
  createWizardDraft,
  saveWizardDraft,
  transitionStepTx,
  wizardDraftKey,
  type WizardDraft,
} from '@/lib/domain';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';

import { StrategyWizardPage } from './StrategyWizardPage';

const DB = 'a'.repeat(32);
const BUILD = 'b'.repeat(64);
const WHEEL_SHA = 'e'.repeat(64);
const ENV = 'f'.repeat(64);
const P_HASH = '1'.repeat(64);
const CFG = 'c'.repeat(64);
const CANON = '{"lots":9007199254740993}';
// 2026-12-17 10:00:00 Asia/Shanghai: 09:31 has passed today, 14:55 has not.
const NOW_US = '1797472800000000';
const BOOK = '{"book":"main","capital_e4":1000000,"routes":[{"account_id":"acc1","share_e8":100000000,"allocation_e4":0}]}';
const SUMMARY = {
  schedules: [
    { id: 'open_rebal', at: '09:31:00' },
    { id: 'close_fix', at: '14:55:00' },
  ],
  windows: [],
};

class FakeEventSource implements EventSourceLike {
  readonly listeners = new Map<string, ((evt: Event) => void)[]>();
  onerror: ((evt: Event) => void) | null = null;
  addEventListener(type: string, fn: (evt: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  emit(type: string, payload: unknown): void {
    const evt = { data: JSON.stringify(payload) } as MessageEvent<string>;
    for (const fn of this.listeners.get(type) ?? []) fn(evt);
  }
  close(): void {}
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

const meta = () => ({
  web: { web_instance: DB, build_id: BUILD, started_us: '1', server_us: '1', sse_clients: '1', sse_clients_max: '4', cache_entries: '0', exec_reconnects: '0' },
  expected: { env: 'sim', execution_group: 'g', db_id: null },
  exec: {
    state: 'live',
    cache_epoch: '1',
    exec_fresh_us: NOW_US,
    observed_boot_seq: '7',
    start: { allowed: false, reason: 'RUNNING' },
    connected: { env: 'sim', execution_group: 'g', db_id: DB, boot_seq: '7', capabilities: ['scoped_writes', 'switch_cas'] },
    last_known: null,
  },
  launch: null,
});

const gen = (g: string, state: string, over: Record<string, string> = {}) => ({
  generation: g,
  state,
  entry_point: 'pkg.mod:Strategy',
  wheel_sha256: WHEEL_SHA,
  env_id: ENV,
  params_hash: '3'.repeat(64),
  book_cfg_hash: 'd'.repeat(64),
  spec_hash: '9'.repeat(64),
  registered_us: '1',
  promoted_us: null,
  ...over,
});

function baseViews(items: unknown[] = []): Record<string, unknown> {
  return {
    strategy_catalog: { items },
    runtime_info: {
      boot_seq: '7',
      exec_state: 'READY',
      truncated: false,
      lifecycle: { state: 'RUNNING', shutdown_attempt: null, phase: null, open_orders_left: null },
      sessions: [],
      actors: [],
      children: [],
    },
    'operations?active_only=true': { items: [] },
  };
}

interface Post {
  readonly url: string;
  readonly body: Record<string, unknown>;
}

interface Tools {
  validate?: (body: Record<string, unknown>, n: number) => unknown;
  jobs?: () => unknown[];
  job?: (id: string, n: number) => unknown;
}

function harness(views: Record<string, unknown>, tools: Tools = {}) {
  const posts: Post[] = [];
  const es = new FakeEventSource();
  let validates = 0;
  let jobGets = 0;
  const fetchMock = vi.fn<FetchLike>(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    if (url === '/api/meta') return json(meta());
    if (url === '/api/subscriptions') {
      const b = body as { rev: string; keys: string[] };
      return json({ rev: b.rev, keys_accepted: String(b.keys.length) });
    }
    if (method === 'POST') posts.push({ url, body });
    if (url === '/api/deploy/catalog') {
      return json({
        origin: 'tool',
        result: [
          { wheel: 'alpha-1.0-py3-none-any.whl', sha256: WHEEL_SHA, dist: 'alpha', version: '1.0', entry_points: [{ name: 'alpha', value: 'pkg.mod:Strategy' }], usable: true, error: null },
        ],
      });
    }
    if (url === '/api/deploy/envs') return json({ origin: 'tool', result: { refs_known: true, envs: [{ env_id: ENV, bytes: '1', refs: [], state: 'UNREFERENCED' }] } });
    if (url === '/api/deploy/jobs' && method === 'GET') return json({ jobs: tools.jobs?.() ?? [] });
    if (url === '/api/deploy/jobs' && method === 'POST') {
      return json({ job: { job_id: 'j-1', kind: 'build-env', state: 'PENDING', created_us: '1', request: { wheel: 'alpha-1.0-py3-none-any.whl' } } }, 202);
    }
    if (url.startsWith('/api/deploy/jobs/')) {
      jobGets += 1;
      return json({ job: tools.job?.(url.slice('/api/deploy/jobs/'.length), jobGets) });
    }
    if (url === '/api/deploy/check-params') {
      return json({
        origin: 'tool',
        result: { ok: true, errors: [], warnings: ['w: late window'], params_canonical: CANON, params_canonical_sha256: P_HASH, plan_hash: '7'.repeat(64), summary: SUMMARY, capabilities: ['FIXED_TIME'] },
      });
    }
    if (url === '/api/validate/strategy-spec') {
      validates += 1;
      return json(tools.validate?.(body, validates) ?? { origin: 'exec', result: { valid: true, config_sha256: CFG, errors: [], warnings: [] } });
    }
    if (url === '/api/actions/strat-deploy') return json({ origin: 'exec', status: 'OK', result: { strategy_id: 's_new', generation: '1', spec_hash: '9'.repeat(64), audit_id: '40' } });
    if (url.startsWith('/api/actions/')) return json({ origin: 'exec', status: 'OK', result: { status: 'ACCEPTED', operation_id: 'op-1', audit_id: '41' } });
    const key = decodeURIComponent(url.replace('/api/views/', ''));
    const data = views[key];
    if (data === undefined) return json({ origin: 'web', forwarded: false, code: 'E_NOT_FOUND' }, 404);
    return json({
      meta: { key, web_instance: DB, cache_epoch: '1', boot_seq: '7', ver: '1', as_of_us: NOW_US, age_ms: '1', stale: false, stale_reason: null },
      data,
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  const engine = new RealtimeEngine({ fetchImpl: fetchMock, eventSourceFactory: () => es, documentRef: null, scheduleRaf: null, subDebounceMs: 5 });
  return { posts, es, engine, views };
}

async function mount(page: 'new' | 's1', views: Record<string, unknown>, tools: Tools = {}) {
  const h = harness(views, tools);
  render(
    <RealtimeProvider engine={h.engine}>
      <MemoryRouter>{page === 'new' ? <StrategyWizardPage mode="new" /> : <StrategyWizardPage mode="deploy" strategyId="s1" />}</MemoryRouter>
    </RealtimeProvider>,
  );
  await act(async () => {
    await Promise.resolve();
    h.es.emit('hello', { client_id: 'c1', web_instance: DB, build_id: BUILD, cache_epoch: '1', boot_seq: '7', web_now_us: NOW_US, exec_fresh_us: NOW_US });
  });
  return h;
}

const step = (n: number) => screen.getByTestId(`wizard-step-${n}`) as HTMLButtonElement;
const btn = (id: string) => screen.getByTestId(id) as HTMLButtonElement;
const enabled = (id: string) =>
  waitFor(
    () => {
      if (btn(id).disabled) {
        const why = document.querySelector('[data-testid^="why-"]')?.textContent ?? '';
        const lock = screen.queryByTestId('wizard-lock-reason')?.textContent ?? '';
        throw new Error(`${id} disabled · ${why} · ${lock}`);
      }
    },
    { timeout: 4000 },
  );
const T = { timeout: 4000 };

/** A draft whose ①–④ are done and whose check-params answer matches the current texts. */
async function checkedDraft(over: Partial<WizardDraft> = {}): Promise<WizardDraft> {
  const d: WizardDraft = {
    ...createWizardDraft('create', 's_new'),
    wheel: 'alpha-1.0-py3-none-any.whl',
    wheelSha256: WHEEL_SHA,
    entryPoint: 'pkg.mod:Strategy',
    envId: ENV,
    paramsText: '{"lots": 9007199254740993}',
    bookText: BOOK,
    step: 5,
    paramsCheck: { ok: true, errors: [], warnings: [], paramsCanonical: CANON, paramsHash: P_HASH, planHash: '7'.repeat(64), summary: SUMMARY, capabilities: [] },
    ...over,
  };
  return { ...d, paramsCheckedFingerprint: await computeParamsFingerprint(d) };
}

const NEW_KEY = wizardDraftKey('create', null, DB, '7');

describe('/strategies/new wizard', () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  it('walks ①→⑤ with lock reasons, the build-env timeline and the read-only trigger plan', async () => {
    const h = await mount('new', baseViews(), {
      job: (_id, n) =>
        n === 1
          ? { job_id: 'j-1', kind: 'build-env', state: 'RUNNING', stage: 'INSTALL', stages_done: ['RESOLVE', 'CREATE'], created_us: '1', log_tail: 'stage RESOLVE\nstage CREATE\nstage INSTALL\n', request: { wheel: 'alpha-1.0-py3-none-any.whl' } }
          : { job_id: 'j-1', kind: 'build-env', state: 'SUCCEEDED', stage: 'PUBLISH', created_us: '1', result: { env_id: ENV, reused: false }, log_tail: 'finish SUCCEEDED\n', request: { wheel: 'alpha-1.0-py3-none-any.whl' } },
    });
    await screen.findByTestId('step-panel-1', {}, T);
    expect(screen.getAllByRole('heading', { level: 1 }).map((x) => x.textContent)).toEqual(['新建策略向导']);
    expect(screen.getAllByRole('listitem').filter((li) => li.querySelector('.qp-wizard-step')).length).toBe(8);
    for (const n of [2, 3, 4, 5, 6, 7, 8]) expect(step(n).disabled).toBe(true);
    expect(step(2).getAttribute('data-state')).toBe('locked');
    expect(screen.getByTestId('wizard-lock-reason').textContent).toContain('先完成 ① 包与标识');
    expect(btn('wizard-next').disabled).toBe(true);

    fireEvent.change(screen.getByTestId('input-strategy-id'), { target: { value: 's_new' } });
    await waitFor(() => expect((screen.getByTestId('select-wheel') as HTMLSelectElement).disabled).toBe(false), T);
    fireEvent.change(screen.getByTestId('select-wheel'), { target: { value: 'alpha-1.0-py3-none-any.whl' } });
    expect((screen.getByTestId('select-entry') as HTMLSelectElement).value).toBe('pkg.mod:Strategy');
    expect(screen.getByTestId('wheel-sha').textContent).toBe(WHEEL_SHA);
    await enabled('wizard-next');
    expect(step(3).disabled).toBe(true);
    fireEvent.click(btn('wizard-next'));

    // ② build-env: six stages, live stage, log; success selects the produced env.
    await screen.findByTestId('step-panel-2');
    expect(screen.getByTestId('wizard-lock-reason').textContent).toContain('先完成 ② 环境');
    fireEvent.click(btn('btn-build-env'));
    const timeline = await screen.findByTestId('build-job', {}, T);
    const stages = within(timeline).getAllByRole('listitem').map((li) => [li.textContent, li.getAttribute('data-step')]);
    expect(stages).toEqual([
      ['RESOLVE', 'done'],
      ['CREATE', 'done'],
      ['INSTALL', 'current'],
      ['SEAL_RUNTIME', 'todo'],
      ['DESCRIBE', 'todo'],
      ['PUBLISH', 'todo'],
    ]);
    expect(within(timeline).getByText(/stage INSTALL/)).toBeTruthy();
    expect(btn('btn-cancel-build')).toBeTruthy();
    expect(h.posts.find((p) => p.url === '/api/deploy/jobs')?.body).toEqual({ kind: 'build-env', request: { wheel: 'alpha-1.0-py3-none-any.whl' } });
    await waitFor(() => expect(screen.getByTestId('current-env').textContent).toBe(ENV), { timeout: 5000 });
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ③ check-params → read-only trigger plan (no edit controls inside it).
    await screen.findByTestId('step-panel-3');
    expect(screen.getByTestId('trigger-plan').textContent).toContain('尚未通过 check-params');
    fireEvent.click(btn('btn-check-params'));
    const plan = await screen.findByText('open_rebal', {}, T);
    const panel = screen.getByTestId('trigger-plan');
    expect(panel.contains(plan)).toBe(true);
    expect(within(panel).queryAllByRole('button')).toHaveLength(0);
    expect(within(panel).queryAllByRole('textbox')).toHaveLength(0);
    expect(panel.textContent).toContain('只读预览');
    expect(h.posts.find((p) => p.url === '/api/deploy/check-params')?.body).toEqual({ env_id: ENV, entry_point: 'pkg.mod:Strategy', params_text: '{}' });
    await enabled('wizard-next');

    // Editing params invalidates the check and re-locks ④+.
    fireEvent.change(within(screen.getByTestId('editor-params')).getByRole('textbox'), { target: { value: '{"lots": 2}' } });
    await waitFor(() => expect(btn('wizard-next').disabled).toBe(true), T);
    expect(screen.getByTestId('wizard-lock-reason').textContent).toContain('先完成 ③ 参数与触发计划');
    fireEvent.click(btn('btn-check-params'));
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    await screen.findByTestId('step-panel-4');
    fireEvent.change(within(screen.getByTestId('editor-book')).getByRole('textbox'), { target: { value: BOOK } });
    await waitFor(() => expect(screen.getByTestId('share-sum').textContent).toContain('100000000'), T);
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));
    await screen.findByTestId('step-panel-5');
    // Back navigation keeps everything; going back never changes completion.
    fireEvent.click(btn('wizard-prev'));
    await screen.findByTestId('step-panel-4');
    expect(step(1).getAttribute('data-state')).toBe('done');
    h.engine.stop();
  });

  it('shows strat_validate field errors and keeps ⑥ locked; re-asks once with the canonical book hash', async () => {
    saveWizardDraft(NEW_KEY, await checkedDraft());
    const h = await mount('new', baseViews(), {
      validate: (_b, n) =>
        n === 1
          ? { origin: 'exec', result: { valid: false, config_sha256: CFG, errors: ['spec.book_cfg_hash: does not match canonical book_config'], warnings: [] } }
          : {
              origin: 'exec',
              result: {
                valid: false,
                config_sha256: CFG,
                errors: ['book_config.routes: share_e8 must sum to 1e8', 'book_config.routes: unknown account acc_x'],
                warnings: [],
              },
            },
    });
    await screen.findByTestId('step-panel-5', {}, T);
    await enabled('btn-validate');
    fireEvent.click(btn('btn-validate'));
    const errs = await screen.findByTestId('validate-errors', {}, T);
    const items = within(errs).getAllByTestId('validate-errors-item').map((li) => li.textContent);
    expect(items).toEqual(['错误 · book_config.routes — share_e8 must sum to 1e8', '错误 · book_config.routes — unknown account acc_x']);
    expect(screen.getByTestId('validate-result').getAttribute('data-valid')).toBe('false');
    const vposts = h.posts.filter((p) => p.url === '/api/validate/strategy-spec');
    expect(vposts).toHaveLength(2);
    expect((vposts[0]?.body['spec'] as Record<string, string>)['book_cfg_hash']).toBe('0'.repeat(64));
    expect((vposts[1]?.body['spec'] as Record<string, string>)['book_cfg_hash']).toBe(CFG);
    // book ints go out as decimal strings, params as the canonical text.
    expect(vposts[1]?.body['book_config']).toEqual({ book: 'main', capital_e4: '1000000', routes: [{ account_id: 'acc1', share_e8: '100000000', allocation_e4: '0' }] });
    expect(vposts[1]?.body['params_canonical']).toBe(CANON);
    expect(step(6).disabled).toBe(true);
    expect(screen.getByTestId('wizard-lock-reason').textContent).toContain('服务端校验未通过');
    expect(h.posts.filter((p) => p.url.startsWith('/api/actions/'))).toHaveLength(0);
    h.engine.stop();
  });

  it('restores a reloaded draft with a 草稿恢复 banner, never sends, and can discard it', async () => {
    let d = await checkedDraft({ step: 4, validatedFingerprint: 'x'.repeat(64), validation: { valid: true, errors: [], warnings: [], configSha256: CFG } });
    d = transitionStepTx(d, 'deploy', { state: 'CONFIRMING', requestKey: 'web.k-confirm' });
    saveWizardDraft(NEW_KEY, d);
    const h = await mount('new', baseViews());
    const banner = await screen.findByTestId('draft-restored-banner', {}, T);
    expect(banner.textContent).toContain('草稿恢复');
    expect(banner.textContent).toContain('④ Book 配置');
    expect(banner.textContent).toContain('需重新核对：⑤ 无副作用校验');
    expect(screen.getByTestId('step-panel-4')).toBeTruthy();
    expect((within(screen.getByTestId('editor-book')).getByRole('textbox') as HTMLTextAreaElement).value).toBe(BOOK);
    // CONFIRMING was not resumed and the validation must be re-run before ⑥.
    await waitFor(() => expect(step(5).disabled).toBe(false), T);
    expect(step(6).disabled).toBe(true);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(h.posts).toHaveLength(0);

    fireEvent.click(btn('btn-discard-restored'));
    await screen.findByTestId('step-panel-1');
    expect(screen.queryByTestId('draft-restored-banner')).toBeNull();
    expect(sessionStorage.getItem(NEW_KEY)).toBeNull();
    expect((screen.getByTestId('input-strategy-id') as HTMLInputElement).value).toBe('');
    h.engine.stop();
  });

  it('downgrades a reloaded IN_FLIGHT registration to UNKNOWN and never resends it', async () => {
    let d = await checkedDraft({ step: 6 });
    d = transitionStepTx(d, 'deploy', { state: 'CONFIRMING', requestKey: 'web.k-flight' });
    d = transitionStepTx(d, 'deploy', { state: 'IN_FLIGHT' });
    saveWizardDraft(NEW_KEY, d);
    const h = await mount('new', baseViews());
    const st = await screen.findByTestId('tx-state-deploy', {}, T);
    expect(st.getAttribute('data-state')).toBe('UNKNOWN');
    expect(st.textContent).toContain('web.k-flight');
    expect(btn('btn-open-deploy').disabled).toBe(true);
    expect(step(6).getAttribute('data-state')).toBe('current');
    expect(h.posts).toHaveLength(0);
    h.engine.stop();
  });

  it('runs ⑥ 登记, ⑦ 激活 and ⑧ 启动 as three independent confirmations', async () => {
    saveWizardDraft(NEW_KEY, await checkedDraft());
    const h = await mount('new', baseViews());
    await screen.findByTestId('step-panel-5', {}, T);
    await enabled('btn-validate');
    fireEvent.click(btn('btn-validate'));
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ⑥ Tier B, reason becomes the note; ⑦ stays locked until the catalog shows the new generation.
    await screen.findByTestId('step-panel-6');
    await enabled('btn-open-deploy');
    expect(btn('btn-open-deploy').getAttribute('data-tier')).toBe('B');
    fireEvent.click(btn('btn-open-deploy'));
    const dep = screen.getByTestId('confirm-deploy');
    expect(dep.getAttribute('data-tier')).toBe('B');
    const depKey = within(dep).getByTestId('confirm-request-key').textContent ?? '';
    expect(dep.querySelector('[data-pin="expected_latest_generation"]')?.textContent).toBe('null');
    expect(dep.querySelector('[data-pin="spec.book_cfg_hash"]')?.textContent).toBe(CFG);
    expect((within(dep).getByTestId('confirm-submit') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(within(dep).getByRole('textbox'), { target: { value: 'first-gen' } });
    // What qp-exec will report once the registration commits (the wizard refetches the catalog after EXECUTED).
    h.views['strategy_catalog'] = {
      items: [{ strategy_id: 's_new', desired_state: 'STOPPED', desired_ver: '1', cleared: true, active_generation: null, latest_generation: '1', last_run: null, recent_generations: [gen('1', 'REGISTERED')], book_ver: null }],
    };
    fireEvent.click(within(dep).getByTestId('confirm-submit'));
    expect((await within(dep).findByTestId('confirm-result', {}, T)).getAttribute('data-outcome')).toBe('EXECUTED');
    fireEvent.click(within(dep).getByTestId('confirm-done'));
    expect(screen.getByTestId('tx-state-deploy').textContent).toContain('已登记代次 #1');
    expect(btn('btn-open-deploy').disabled).toBe(true);
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ⑦ Tier A switch with CAS pins from the live catalog row.
    await screen.findByTestId('step-panel-7');
    await enabled('btn-open-switch');
    fireEvent.click(btn('btn-open-switch'));
    const sw = screen.getByTestId('confirm-switch');
    expect(sw.getAttribute('data-tier')).toBe('A');
    const swKey = within(sw).getByTestId('confirm-request-key').textContent ?? '';
    fireEvent.click(within(sw).getByTestId('confirm-ack'));
    h.views['strategy_catalog'] = {
      items: [{ strategy_id: 's_new', desired_state: 'STOPPED', desired_ver: '2', cleared: true, active_generation: '1', latest_generation: '1', last_run: null, recent_generations: [gen('1', 'ACTIVE')], book_ver: '1' }],
    };
    fireEvent.click(within(sw).getByTestId('confirm-submit'));
    expect((await within(sw).findByTestId('confirm-result', {}, T)).getAttribute('data-outcome')).toBe('EXECUTED');
    fireEvent.click(within(sw).getByTestId('confirm-done'));
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ⑧ Tier A start: the passed fixed-time trigger is called out; the later one is not.
    await screen.findByTestId('step-panel-8');
    const warn = await screen.findByTestId('passed-trigger-warning', {}, T);
    expect(warn.textContent).toContain('今日已过定点触发不补');
    expect(warn.textContent).toContain('open_rebal 09:31:00');
    expect(warn.textContent).not.toContain('close_fix');
    await enabled('btn-open-start');
    fireEvent.click(btn('btn-open-start'));
    const st = screen.getByTestId('confirm-start');
    expect(within(st).getByTestId('passed-trigger-warning')).toBeTruthy();
    const stKey = within(st).getByTestId('confirm-request-key').textContent ?? '';
    fireEvent.click(within(st).getByTestId('confirm-ack'));
    fireEvent.click(within(st).getByTestId('confirm-submit'));
    expect((await within(st).findByTestId('confirm-result', {}, T)).getAttribute('data-outcome')).toBe('EXECUTED');
    fireEvent.click(within(st).getByTestId('confirm-done'));
    await waitFor(() => expect(step(8).getAttribute('data-state')).toBe('current'), T);
    expect(screen.getByTestId('tx-state-start').getAttribute('data-state')).toBe('EXECUTED');

    const writes = h.posts.filter((p) => p.url.startsWith('/api/actions/'));
    expect(writes.map((p) => p.url)).toEqual(['/api/actions/strat-deploy', '/api/actions/strat-switch', '/api/actions/strat-start']);
    expect(new Set([depKey, swKey, stKey]).size).toBe(3);
    expect(writes.map((p) => p.body['request_key'])).toEqual([depKey, swKey, stKey]);
    expect(writes.every((p) => p.body['scope_key'] === 'STRATEGY:s_new')).toBe(true);
    expect(writes[0]?.body['params']).toMatchObject({
      strategy_id: 's_new',
      expected_latest_generation: null,
      spec: { wheel_sha256: WHEEL_SHA, entry_point: 'pkg.mod:Strategy', env_id: ENV, params_hash: P_HASH, book_cfg_hash: CFG },
      params_canonical: CANON,
      note: 'first-gen',
    });
    expect(writes[1]?.body['params']).toEqual({ strategy_id: 's_new', target_generation: '1', expected_active_generation: null, expected_book_ver: null });
    expect(writes[2]?.body['params']).toEqual({ strategy_id: 's_new', generation: '1', expected_desired_ver: '2' });
    h.engine.stop();
  });
});

describe('/strategies/:id/deploy', () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  const P3 = '3'.repeat(64);
  const B3 = 'd'.repeat(64);
  const deployViews = () => ({
    ...baseViews([
      {
        strategy_id: 's1',
        desired_state: 'RUNNING',
        desired_ver: '9',
        cleared: true,
        active_generation: '3',
        latest_generation: '4',
        last_run: null,
        recent_generations: [gen('4', 'REGISTERED', { params_hash: '4'.repeat(64) }), gen('3', 'ACTIVE')],
        book_ver: '17',
      },
    ]),
    'strategy_generations?strategy_id=s1': { strategy_id: 's1', items: [gen('4', 'REGISTERED', { params_hash: '4'.repeat(64) }), gen('3', 'ACTIVE')], next_before: null },
    [`config_blob?kind=PARAMS&sha256=${P3}`]: { kind: 'PARAMS', sha256: P3, body: '{"lots":9007199254740993,"mode":"a"}', created_us: '1' },
    [`config_blob?kind=BOOK_CONFIG&sha256=${B3}`]: { kind: 'BOOK_CONFIG', sha256: B3, body: BOOK, created_us: '1' },
  });

  it('pre-fills from the active generation, locks identity and book, diffs and pins expected_latest_generation', async () => {
    const h = await mount('s1', deployViews());
    expect(screen.getAllByRole('heading', { level: 1 }).map((x) => x.textContent)).toEqual(['登记新代次 · s1']);
    await screen.findByTestId('locked-strategy-id', {}, T);
    expect(screen.queryByTestId('input-strategy-id')).toBeNull();
    await waitFor(() => expect(screen.getByTestId('wheel-sha').textContent).toBe(WHEEL_SHA), T);
    await waitFor(() => expect((screen.getByTestId('select-wheel') as HTMLSelectElement).value).toBe('alpha-1.0-py3-none-any.whl'), T);
    // A pristine pre-filled page is not a draft: nothing persisted, no discard button.
    expect(screen.queryByTestId('btn-discard-draft')).toBeNull();
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));
    await screen.findByTestId('step-panel-2');
    expect(screen.getByTestId('current-env').textContent).toBe(ENV);
    fireEvent.click(btn('wizard-next'));
    await screen.findByTestId('step-panel-3');
    const params = within(screen.getByTestId('editor-params')).getByRole('textbox') as HTMLTextAreaElement;
    expect(params.value).toBe('{"lots":9007199254740993,"mode":"a"}');
    fireEvent.change(params, { target: { value: '{"lots":9007199254740993,"mode":"b"}' } });
    fireEvent.click(btn('btn-check-params'));
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ④ book must keep the base book id.
    await screen.findByTestId('step-panel-4');
    const book = within(screen.getByTestId('editor-book')).getByRole('textbox');
    fireEvent.change(book, { target: { value: BOOK.replace('"main"', '"other"') } });
    await waitFor(() => expect(screen.getByTestId('wizard-lock-reason').textContent).toContain('不得改变 book'), T);
    expect(btn('wizard-next').disabled).toBe(true);
    fireEvent.change(book, { target: { value: BOOK } });
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    // ⑤ diff against base #3: params changed, book unchanged, env/wheel/entry unchanged.
    await screen.findByTestId('step-panel-5');
    fireEvent.click(btn('btn-validate'));
    await screen.findByTestId('validate-result', {}, T);
    const diff = screen.getByTestId('deploy-diff');
    expect(diff.textContent).toContain('与基准代次 #3');
    expect(screen.getByTestId('deploy-diff-params-counts').textContent).toBe('新增 0 · 删除 0 · 变更 1 · 未变 1');
    expect(screen.getByTestId('deploy-diff-book-counts').textContent).toContain('变更 0');
    expect(within(diff).getByRole('row', { name: /env_id/ }).getAttribute('data-kind')).toBe('same');
    expect(within(diff).getByRole('row', { name: /params_hash/ }).getAttribute('data-kind')).toBe('changed');
    await enabled('wizard-next');
    fireEvent.click(btn('wizard-next'));

    await screen.findByTestId('step-panel-6');
    await enabled('btn-open-deploy');
    fireEvent.click(btn('btn-open-deploy'));
    const dlg = screen.getByTestId('confirm-deploy');
    expect(dlg.querySelector('[data-pin="expected_latest_generation"]')?.textContent).toBe('4');
    expect(dlg.querySelector('[data-pin="strategy_id"]')?.textContent).toBe('s1');
    fireEvent.click(within(dlg).getByTestId('confirm-cancel'));
    expect(screen.queryByTestId('confirm-deploy')).toBeNull();
    expect(screen.getByTestId('tx-state-deploy').getAttribute('data-state')).toBe('IDLE');
    expect(h.posts.filter((p) => p.url.startsWith('/api/actions/'))).toHaveLength(0);
    // The operator's work is now a persisted draft (isolated by db_id / boot_seq).
    expect(sessionStorage.getItem(wizardDraftKey('deploy', 's1', DB, '7'))).not.toBeNull();
    h.engine.stop();
  });
});
