import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const vk = await import(lib('viewkey.js'));
const g = await import(lib('guards.js'));
const lv = await import(lib('liveness.js'));
const ac = await import(lib('actions.js'));
const rs = await import(lib('restore.js'));
const sse = await import(lib('sse.js'));
const dec = await import(lib('decimal.js'));

const H32 = 'a'.repeat(32);
const H64 = 'b'.repeat(64);

test('viewKey: sorted names, RFC 3986 unreserved only, upper-case hex, %20', () => {
  assert.equal(vk.viewKey('runtime_info'), 'runtime_info');
  assert.equal(vk.viewKey('activity', { kind: 'orders', account_id: 'a1' }), 'activity?account_id=a1&kind=orders');
  assert.equal(vk.viewKey('x', { q: "a b!'()*~._-/" }), 'x?q=a%20b%21%27%28%29%2A~._-%2F');
  assert.equal(vk.viewKey('x', { b: true, n: null, u: undefined }), 'x?b=true');
  assert.equal(vk.viewPath('a?b=1'), '/api/views/a?b=1');
});

test('isSubscribable mirrors the server registry', () => {
  assert.equal(vk.isSubscribable('barriers'), true);
  assert.equal(vk.isSubscribable('activity?kind=orders'), true);
  assert.equal(vk.isSubscribable('activity?before=5&kind=orders'), false);
  assert.equal(vk.isSubscribable('config_blob?kind=spec&sha256=x'), false);
  assert.equal(vk.isSubscribable('strategy_generations?strategy_id=s'), false);
});

const meta = (over = {}) => ({
  web: { web_instance: H32, build_id: H64, started_us: '1', server_us: '2', sse_clients: '0', sse_clients_max: '4', cache_entries: '0', exec_reconnects: '0' },
  expected: { env: 'sim', execution_group: 'g', db_id: null },
  exec: { state: 'live', cache_epoch: '1', exec_fresh_us: '2', observed_boot_seq: '3', start: { allowed: false, reason: 'RUNNING' },
    connected: { env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '3', capabilities: ['scoped_writes'] }, last_known: null },
  launch: null,
  ...over,
});

test('validateMeta rejects numbers in int positions, identity mismatch and impossible states', () => {
  assert.notEqual(g.validateMeta(meta()), null);
  const m1 = meta(); m1.web.sse_clients = 0;
  assert.equal(g.validateMeta(m1), null);
  const m2 = meta(); m2.exec.connected.env = 'prod';
  assert.equal(g.validateMeta(m2), null);
  const m3 = meta(); m3.exec.state = 'lost';
  assert.equal(g.validateMeta(m3), null, 'connected identity with a lost link is contradictory');
  const m4 = meta(); m4.exec.state = 'weird';
  assert.equal(g.validateMeta(m4), null);
});

test('validateEvent: unknown names and malformed payloads are dropped', () => {
  assert.equal(g.validateEvent('nope', {}), null);
  assert.equal(g.validateEvent('upd', { key: 'k', ver: 1, cache_epoch: '1' }), null);
  assert.notEqual(g.validateEvent('upd', { key: 'k', ver: '1', cache_epoch: '1' }), null);
  assert.equal(g.validateEvent('fresh', { web_now_us: '-0', exec_fresh_us: null }), null);
  assert.notEqual(g.validateEvent('stale', { all: true }), null);
  assert.equal(g.validateEvent('stale', { keys: [1] }), null);
  assert.equal(g.validateViewMeta({ key: 'k', web_instance: H32, cache_epoch: '1', ver: '1', as_of_us: null, age_ms: null, stale: 'no', stale_reason: null }), false);
});

test('liveness: green only with stream + live qp-exec + fresh <= 5 s + accepted subscriptions', () => {
  const ok = { meta: meta(), transport: 'stream', streamDead: false, execAgeMs: 100, subsAccepted: true };
  assert.deepEqual(lv.liveness(ok), { live: true, reason: null });
  assert.equal(lv.liveness({ ...ok, execAgeMs: null }).reason, 'FRESHNESS_UNKNOWN');
  assert.equal(lv.liveness({ ...ok, execAgeMs: 5001 }).reason, 'EXEC_STALE');
  assert.equal(lv.liveness({ ...ok, subsAccepted: false }).reason, 'SUBS_PENDING');
  assert.equal(lv.liveness({ ...ok, streamDead: true }).reason, 'STREAM_DEAD');
  assert.equal(lv.liveness({ ...ok, transport: 'capacity' }).reason, 'CAPACITY');
  const m = meta(); m.exec.state = 'unresponsive';
  assert.equal(lv.liveness({ ...ok, meta: m }).reason, 'EXEC_UNRESPONSIVE');
  for (const r of ['CONSOLE_DOWN', 'CAPACITY', 'CONNECTING', 'NO_STREAM', 'STREAM_DEAD', 'EXEC_UNRESPONSIVE', 'EXEC_LOST', 'FRESHNESS_UNKNOWN', 'EXEC_STALE', 'SUBS_PENDING']) {
    assert.equal(typeof lv.LIVENESS_TEXT[r], 'string', r);
  }
});

test('classify: delivery-unknown and E_INTERNAL are never shown as rejected', () => {
  assert.equal(ac.classify(200, { origin: 'exec', status: 'OK' }), 'EXECUTED');
  assert.equal(ac.classify(503, { origin: 'web', forwarded: false, code: 'E_CAPABILITY' }), 'REJECTED');
  assert.equal(ac.classify(409, { origin: 'exec', status: 'ERR', code: 'E_CONFLICT' }), 'REJECTED');
  assert.equal(ac.classify(502, { origin: 'exec', status: 'ERR', code: 'E_INTERNAL' }), 'UNKNOWN');
  assert.equal(ac.classify(502, { origin: 'web', forwarded: true, code: 'E_DELIVERY_UNKNOWN' }), 'UNKNOWN');
  assert.equal(ac.classify(0, null), 'UNKNOWN');
  assert.match(ac.newRequestKey(() => 'u-1'), /^web\.u-1$/);
});

test('ReceiptLedger: persists, voids on instance change, blocks re-sending an UNKNOWN write', () => {
  const mem = new Map();
  const storage = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) };
  const led = new ac.ReceiptLedger(storage);
  led.add({ request_key: 'web.1', action: 'strat-stop', scope_key: 'STRATEGY:s', state: 'UNKNOWN', web_instance: 'w', build_id: 'b', boot_seq: '3' });
  led.add({ request_key: 'web.2', action: 'pause', scope_key: 'GLOBAL', state: 'UNKNOWN', web_instance: 'w', build_id: 'b', boot_seq: '3' });
  assert.equal(new ac.ReceiptLedger(storage).list().length, 2);
  assert.equal(led.blocking('strat-stop', 'STRATEGY:s').request_key, 'web.1');
  assert.equal(led.blocking('strat-stop', 'STRATEGY:t'), null);
  assert.equal(led.blocking('pause', 'GLOBAL'), null, 'pause / freeze are never blocked');
  led.voidMismatched({ web_instance: 'w', build_id: 'b', boot_seq: '4' });
  assert.deepEqual(led.list().map((r) => r.state), ['VOID', 'VOID']);
  const broken = new ac.ReceiptLedger({ getItem: () => '{bad', setItem: () => { throw new Error('full'); } });
  assert.deepEqual(broken.list(), []);
  broken.add({ request_key: 'x' });
});

test('serial restore: one at a time, stop at first non-success, rest SKIPPED', async () => {
  const order = [];
  const rows = [{ strategy_id: 'a' }, { strategy_id: 'b' }, { strategy_id: 'c' }];
  let inflight = 0;
  const out = await rs.runSerialRestore(rows, {
    start: async (r) => { inflight += 1; assert.equal(inflight, 1); order.push(r.strategy_id); return { ok: true, operation_id: `op-${r.strategy_id}` }; },
    waitOperation: async (op) => { inflight -= 1; return op === 'op-b' ? 'FAILED' : 'SUCCEEDED'; },
  });
  assert.deepEqual(order, ['a', 'b']);
  assert.deepEqual(out.map((r) => r.state), ['SUCCEEDED', 'FAILED', 'SKIPPED']);
  const rej = await rs.runSerialRestore(rows, { start: async () => ({ ok: false, reason: 'E_BUSY' }), waitOperation: async () => 'SUCCEEDED' });
  assert.deepEqual(rej.map((r) => [r.state, r.reason]), [['FAILED', 'E_BUSY'], ['SKIPPED', null], ['SKIPPED', null]]);
});

test('lastRunCandidates: BigInt boot_seq - 1 beyond 2^53, unchanged active generation only', () => {
  const items = [
    { strategy_id: 'a', active_generation: '2', last_run: { boot_seq: '9007199254740992', generation: '2' } },
    { strategy_id: 'b', active_generation: '3', last_run: { boot_seq: '9007199254740992', generation: '2' } },
    { strategy_id: 'c', active_generation: null, last_run: { boot_seq: '9007199254740992', generation: '2' } },
    { strategy_id: 'd', active_generation: '2', last_run: { boot_seq: '9007199254740991', generation: '2' } },
    { strategy_id: 'e', active_generation: '2', last_run: null },
  ];
  const r = rs.lastRunCandidates(items, '9007199254740993');
  assert.deepEqual(r.candidates.map((s) => s.strategy_id), ['a']);
  assert.deepEqual(r.excluded.map((s) => s.strategy_id), ['b', 'c']);
  assert.deepEqual(rs.lastRunCandidates(items, null), { candidates: [], excluded: [] });
  assert.equal(dec.prevDec('9007199254740993'), '9007199254740992');
});

test('watchdog fails closed on a backwards clock; first stream is "connecting"; capacity wins', () => {
  let t = 1000;
  const wd = new sse.Watchdog(() => t);
  assert.equal(wd.streamDead(), true);
  wd.feed('fresh', { web_now_us: '1000000', exec_fresh_us: '1000000' });
  assert.equal(wd.streamDead(), false);
  t = 500;
  assert.equal(wd.streamDead(), true);
  assert.equal(wd.execAgeMs(), null);
  wd.reset();
  assert.equal(wd.streamDead(), true);
  assert.equal(sse.transportState({ streamAlive: false, metaOk: null, capacity: false, everConnected: false }), 'connecting');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: true, capacity: true, everConnected: false }), 'capacity');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: false, capacity: false, everConnected: false }), 'console_down');
});

test('CLI templates follow the qp admin parser (argv shape)', async () => {
  const c = await import(lib('cli.js'));
  assert.equal(c.CLI_STATUS, 'qp admin status');
  assert.equal(
    c.cliBarrierClose({ scope_level: 'ACCOUNT', account_id: 'acc_a', symbol: null, barrier_id: '11', state_ver: '3' }),
    'qp admin barrier-close --account acc_a --barrier-id 11 --barrier-ver 3 --evidence "<evidence-file>" --reason "<reason>"',
  );
  assert.equal(
    c.cliBarrierClose({ scope_level: 'SYMBOL', account_id: 'acc_a', symbol: '600519.SH', barrier_id: '12', state_ver: '4' }),
    'qp admin unfreeze --account acc_a --symbol 600519.SH --barrier-id 12 --barrier-ver 4 --evidence "<evidence-file>" --reason "<reason>"',
  );
  assert.equal(
    c.cliResume({ pause_id: 'p-2', pause_ver: '3', kind: 'SHUTDOWN', verify_audit_id: '77', scope_key: 'BOOK:alpha_1:main' }),
    'qp admin resume --pause-id p-2 --pause-ver 3 --kind SHUTDOWN --verify-audit-id 77 --scope BOOK --target alpha_1:main --reason "<reason>"',
  );
  assert.equal(c.cliScopeArgs('GLOBAL'), '--scope GLOBAL');
  assert.equal(c.cliScopeArgs('ACCOUNT:acc_a'), '--scope ACCOUNT --target acc_a');
  assert.equal(c.cliShutdownVerify({ pause_id: 'p-2', pause_ver: '3' }), 'qp admin shutdown-verify --pause-id p-2 --pause-ver 3 --reason "<reason>"');
  for (const cmd of [c.cliResume({ pause_id: 'p', pause_ver: '1', kind: 'EMERGENCY', verify_audit_id: null, scope_key: 'GLOBAL' })]) {
    assert.doesNotMatch(cmd, /qp ctl|--state-ver|--scope [A-Z]+:/);
  }
});

test('receipt reads: only a 200 NOT_FOUND means "no committed record yet"; read failures stay distinct', () => {
  const o = ac.receiptOutcome;
  assert.equal(o(200, { outcome: 'COMMITTED' }).state, 'EXECUTED');
  assert.deepEqual([o(200, { outcome: 'NOT_FOUND' }).notFound, o(200, { outcome: 'NOT_FOUND' }).done], [true, false]);
  const cap = o(501, { origin: 'web', code: 'E_CAPABILITY', capability: 'audit_receipt' });
  assert.equal(cap.done, true);
  assert.match(cap.note, /不支持回执查询/);
  const down = o(503, { code: 'E_EXEC_UNAVAILABLE' });
  assert.equal(down.done, false);
  assert.match(down.note, /E_EXEC_UNAVAILABLE/);
  const conflict = o(409, { origin: 'exec', code: 'E_INTERNAL' });
  assert.match(conflict.note, /409 E_INTERNAL/);
  for (const r of [cap, down, conflict, o(0, null)]) {
    assert.equal(r.state, 'UNKNOWN');
    assert.equal(r.notFound, undefined);
    assert.doesNotMatch(r.note, /未见已提交记录|未执行/);
  }
});

const pv = await import(lib('preview.js'));
const pause = { pause_id: 'p-1', kind: 'MANUAL', scope_key: 'GLOBAL', pause_ver: '2' };
const view = (over = {}) => ({
  pause, complete: true, evidence_digest: 'd'.repeat(64),
  paths: [{ strategy_id: 's', book: 'main', may_trade: true }, { strategy_id: 't', book: 'main', may_trade: false }],
  strategies: [
    { strategy_id: 's', target: { book: 'main', abs_deadline_us: '9007199254740993000' } },
    { strategy_id: 't', target: { book: 'main', abs_deadline_us: '5' } },
  ],
  ...over,
});
const vmeta = (over = {}) => ({ web_instance: 'w', cache_epoch: '3', boot_seq: '7', stale: false, ...over });
const ok = () => ({ status: 200, body: { meta: vmeta(), view: view(), digest_ok: true } });
const base = { shown: { meta: vmeta(), data: view() }, pause, webNowUs: '1', instance: vmeta(), ctx: { boot_seq: '7' } };

test('resume confirm: instance, epoch, boot, four pause fields, digest and target deadline are all checked', () => {
  assert.equal(pv.confirmCheck({ ...base, ...ok() }), null);
  const bad = [
    { status: 503, body: { code: 'E_EXEC_UNAVAILABLE' } },
    { ...ok(), body: { ...ok().body, meta: vmeta({ web_instance: 'w2' }) } },
    { ...ok(), body: { ...ok().body, meta: vmeta({ cache_epoch: '4' }) } },
    { ...ok(), body: { ...ok().body, meta: vmeta({ boot_seq: '8' }) } },
    { ...ok(), body: { ...ok().body, meta: vmeta({ stale: true }) } },
    { ...ok(), body: { ...ok().body, digest_ok: false } },
    { ...ok(), body: { ...ok().body, view: view({ evidence_digest: 'e'.repeat(64) }) } },
    { ...ok(), body: { ...ok().body, view: view({ complete: false }) } },
    ...['pause_id', 'kind', 'scope_key', 'pause_ver'].map((k) => ({ ...ok(), body: { ...ok().body, view: view({ pause: { ...pause, [k]: 'x' } }) } })),
  ];
  for (const b of bad) assert.notEqual(pv.confirmCheck({ ...base, ...b }), null, JSON.stringify(b).slice(0, 120));
  assert.notEqual(pv.confirmCheck({ ...base, ...ok(), instance: vmeta({ cache_epoch: '9' }) }), null);
  assert.notEqual(pv.confirmCheck({ ...base, ...ok(), ctx: { boot_seq: '8' } }), null);
  assert.notEqual(pv.confirmCheck({ ...base, ...ok(), webNowUs: '9007199254740993000' }), null);
});

test('preview expiry uses only may_trade targets and exact decimal comparison', () => {
  assert.equal(pv.previewDeadline(view()), '9007199254740993000');
  assert.equal(pv.previewExpired(view(), '9007199254740992999'), null);
  assert.match(pv.previewExpired(view(), '9007199254740993000'), /到期/);
  assert.match(pv.previewExpired(view(), null), /时钟未知/);
  assert.equal(pv.previewExpired(view({ paths: [] }), null), null);
});

test('deploy CAS expectations come from the live catalog; unknown catalog blocks', async () => {
  const cas = await import(lib('cas.js'));
  const live = { state: 'LIVE', data: { items: [{ strategy_id: 's', latest_generation: '4', active_generation: '3', book_ver: '9' }] } };
  assert.deepEqual(cas.deployExpect(live, 's'), { block: null, latest: '4', active: '3', bookVer: '9' });
  assert.deepEqual(cas.deployExpect(live, 'new_one'), { block: null, latest: null, active: null, bookVer: null });
  for (const v of [{ state: 'STALE', data: live.data }, { state: 'NOT_LOADED' }, null]) assert.notEqual(cas.deployExpect(v, 's').block, null);
});
