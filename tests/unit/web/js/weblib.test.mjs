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
  web: { web_instance: H32, build_id: H64, started_us: '1', server_us: '2', sse_clients: '0', sse_clients_max: '4', cache_entries: '0', l2_reconnects: '0' },
  expected: { env: 'sim', execution_group: 'g', db_id: null },
  l2: { state: 'live', cache_epoch: '1', l2_fresh_us: '2', observed_boot_seq: '3', start: { allowed: false, reason: 'RUNNING' },
    connected: { env: 'sim', execution_group: 'g', db_id: H32, boot_seq: '3', capabilities: ['scoped_writes'] }, last_known: null },
  launch: null,
  ...over,
});

test('validateMeta rejects numbers in int positions, identity mismatch and impossible states', () => {
  assert.notEqual(g.validateMeta(meta()), null);
  const m1 = meta(); m1.web.sse_clients = 0;
  assert.equal(g.validateMeta(m1), null);
  const m2 = meta(); m2.l2.connected.env = 'prod';
  assert.equal(g.validateMeta(m2), null);
  const m3 = meta(); m3.l2.state = 'lost';
  assert.equal(g.validateMeta(m3), null, 'connected identity with a lost link is contradictory');
  const m4 = meta(); m4.l2.state = 'weird';
  assert.equal(g.validateMeta(m4), null);
});

test('validateEvent: unknown names and malformed payloads are dropped', () => {
  assert.equal(g.validateEvent('nope', {}), null);
  assert.equal(g.validateEvent('upd', { key: 'k', ver: 1, cache_epoch: '1' }), null);
  assert.notEqual(g.validateEvent('upd', { key: 'k', ver: '1', cache_epoch: '1' }), null);
  assert.equal(g.validateEvent('fresh', { web_now_us: '-0', l2_fresh_us: null }), null);
  assert.notEqual(g.validateEvent('stale', { all: true }), null);
  assert.equal(g.validateEvent('stale', { keys: [1] }), null);
  assert.equal(g.validateViewMeta({ key: 'k', web_instance: H32, cache_epoch: '1', ver: '1', as_of_us: null, age_ms: null, stale: 'no', stale_reason: null }), false);
});

test('liveness: green only with stream + live L2 + fresh <= 5 s + accepted subscriptions', () => {
  const ok = { meta: meta(), transport: 'stream', streamDead: false, l2AgeMs: 100, subsAccepted: true };
  assert.deepEqual(lv.liveness(ok), { live: true, reason: null });
  assert.equal(lv.liveness({ ...ok, l2AgeMs: null }).reason, 'FRESHNESS_UNKNOWN');
  assert.equal(lv.liveness({ ...ok, l2AgeMs: 5001 }).reason, 'L2_STALE');
  assert.equal(lv.liveness({ ...ok, subsAccepted: false }).reason, 'SUBS_PENDING');
  assert.equal(lv.liveness({ ...ok, streamDead: true }).reason, 'STREAM_DEAD');
  assert.equal(lv.liveness({ ...ok, transport: 'capacity' }).reason, 'CAPACITY');
  const m = meta(); m.l2.state = 'unresponsive';
  assert.equal(lv.liveness({ ...ok, meta: m }).reason, 'L2_UNRESPONSIVE');
  for (const r of ['CONSOLE_DOWN', 'CAPACITY', 'CONNECTING', 'NO_STREAM', 'STREAM_DEAD', 'L2_UNRESPONSIVE', 'L2_LOST', 'FRESHNESS_UNKNOWN', 'L2_STALE', 'SUBS_PENDING']) {
    assert.equal(typeof lv.LIVENESS_TEXT[r], 'string', r);
  }
});

test('classify: delivery-unknown and E_INTERNAL are never shown as rejected', () => {
  assert.equal(ac.classify(200, { origin: 'l2', status: 'OK' }), 'EXECUTED');
  assert.equal(ac.classify(503, { origin: 'web', forwarded: false, code: 'E_CAPABILITY' }), 'REJECTED');
  assert.equal(ac.classify(409, { origin: 'l2', status: 'ERR', code: 'E_CONFLICT' }), 'REJECTED');
  assert.equal(ac.classify(502, { origin: 'l2', status: 'ERR', code: 'E_INTERNAL' }), 'UNKNOWN');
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
  wd.feed('fresh', { web_now_us: '1000000', l2_fresh_us: '1000000' });
  assert.equal(wd.streamDead(), false);
  t = 500;
  assert.equal(wd.streamDead(), true);
  assert.equal(wd.l2AgeMs(), null);
  wd.reset();
  assert.equal(wd.streamDead(), true);
  assert.equal(sse.transportState({ streamAlive: false, metaOk: null, capacity: false, everConnected: false }), 'connecting');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: true, capacity: true, everConnected: false }), 'capacity');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: false, capacity: false, everConnected: false }), 'console_down');
});
