import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const s = await import(lib('store.js'));

const hello = (over = {}) => ({ web_instance: 'w1', web_ver: '0.1.0', build_id: 'b1', client_id: 'c1', cache_epoch: '1', boot_seq: '7', ...over });
const env = (ver, stale = false, over = {}) => ({ meta: { web_instance: 'w1', cache_epoch: '1', ver, stale, ...over }, data: { ver } });

test('first load is NOT_LOADED, never an empty value', () => {
  const st = new s.ViewStore();
  assert.deepEqual(st.view('k'), { state: 'NOT_LOADED', data: undefined, meta: null });
});

test('monotonic acceptance by BigInt ver', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  const t1 = st.beginFetch('k');
  const t2 = st.beginFetch('k');
  assert.equal(st.accept(t2, env('9007199254740993')), s.ACCEPTED);
  assert.equal(st.accept(t1, env('9007199254740992')), s.DROP_VER);
  assert.equal(st.view('k').data.ver, '9007199254740993');
  assert.equal(st.view('k').state, 'LIVE');
});

test('wrong instance or epoch is dropped', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  const t = st.beginFetch('k');
  assert.equal(st.accept(t, env('1', false, { web_instance: 'w0' })), s.DROP_INSTANCE);
  assert.equal(st.accept(t, env('1', false, { cache_epoch: '0' })), s.DROP_INSTANCE);
  assert.equal(st.accept(t, { meta: { ver: 1, stale: false } }), s.DROP_MALFORMED);
  assert.equal(st.accept(t, { meta: { web_instance: 'w1', cache_epoch: '1', ver: '1' } }), s.DROP_MALFORMED);
});

test('fence: a GET issued before a stale event cannot repaint the key fresh', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  const old = st.beginFetch('k');
  st.onStale({ keys: ['k'] });
  assert.equal(st.view('k').state, 'NOT_LOADED');
  assert.equal(st.accept(old, env('5')), s.DROP_FENCE);
  const fresh = st.beginFetch('k');
  assert.equal(st.accept(fresh, env('5')), s.ACCEPTED);
  st.onStale({ all: true });
  assert.equal(st.view('k').state, 'STALE');
});

test('same ver with stale false clears STALE (server revalidated the key)', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.accept(st.beginFetch('k'), env('5', true));
  assert.equal(st.view('k').state, 'STALE');
  assert.equal(st.accept(st.beginFetch('k'), env('5', false)), s.ACCEPTED);
  assert.equal(st.view('k').state, 'LIVE');
});

test('epoch change marks everything stale; new build locks writes', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.accept(st.beginFetch('k'), env('5'));
  assert.equal(st.onHello(hello({ cache_epoch: '2' })).epochChanged, true);
  assert.equal(st.view('k').state, 'STALE');
  assert.equal(st.writesLocked, false);
  assert.equal(st.onHello(hello({ cache_epoch: '2', build_id: 'b2' })).writesLocked, true);
  const st2 = new s.ViewStore();
  st2.onHello(hello());
  assert.equal(st2.onHello(hello({ web_instance: 'w9' })).writesLocked, true);
});

test('upd only triggers a fetch for subscribed keys with a newer ver in the current epoch', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  assert.equal(st.onUpd({ key: 'k', ver: '1', cache_epoch: '1' }), false);
  st.addSub('k');
  assert.equal(st.onUpd({ key: 'k', ver: '1', cache_epoch: '1' }), true);
  st.accept(st.beginFetch('k'), env('3'));
  assert.equal(st.onUpd({ key: 'k', ver: '2', cache_epoch: '1' }), false);
  assert.equal(st.onUpd({ key: 'k', ver: '4', cache_epoch: '1' }), true);
  assert.equal(st.onUpd({ key: 'k', ver: '9', cache_epoch: '0' }), false);
  assert.equal(st.onUpd({ key: 'k', ver: 9, cache_epoch: '1' }), false);
  st.addSub('a');
  assert.deepEqual(st.subscribedKeys(), ['a', 'k']);
  st.removeSub('k');
  st.removeSub('k');
  assert.deepEqual(st.subscribedKeys(), ['a']);
});

test('304 keeps content and takes the stale bit only for same epoch + ver', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.accept(st.beginFetch('k'), env('3'), '"e"');
  const h = (over = {}) => ({ cacheEpoch: '1', ver: '3', stale: true, ...over });
  assert.equal(st.acceptNotModified(st.beginFetch('k'), h()), s.ACCEPTED);
  assert.equal(st.view('k').state, 'STALE');
  assert.equal(st.acceptNotModified(st.beginFetch('k'), h({ stale: false })), s.ACCEPTED);
  assert.equal(st.view('k').state, 'LIVE');
  assert.equal(st.acceptNotModified(st.beginFetch('k'), h({ cacheEpoch: '2' })), s.DROP_INSTANCE);
  assert.equal(st.acceptNotModified(st.beginFetch('k'), h({ ver: '4' })), s.DROP_VER);
  assert.equal(st.acceptNotModified(st.beginFetch('k'), h({ stale: null })), s.DROP_MALFORMED);
  assert.equal(st.acceptNotModified(st.beginFetch('never'), h()), s.DROP_FENCE);
});

test('first GET after a fence bump is unconditional; a 304 to an older token is dropped', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.accept(st.beginFetch('k'), env('3'), '"e"');
  const before = st.beginFetch('k');
  assert.equal(before.etag, '"e"');
  st.bumpFence(['k']);
  assert.equal(st.acceptNotModified(before, { cacheEpoch: '1', ver: '3', stale: false }), s.DROP_FENCE);
  const after = st.beginFetch('k');
  assert.equal(after.etag, null);
  assert.equal(st.acceptNotModified(after, { cacheEpoch: '1', ver: '3', stale: false }), s.DROP_FENCE);
  assert.equal(st.accept(after, env('3'), '"e2"'), s.ACCEPTED);
  assert.equal(st.beginFetch('k').etag, '"e2"');
});

test('markFailed: never-loaded key is ERROR, loaded key keeps data but goes STALE', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.markFailed('a');
  assert.equal(st.view('a').state, 'ERROR');
  st.accept(st.beginFetch('b'), env('1'), null);
  st.markFailed('b');
  assert.equal(st.view('b').state, 'STALE');
  assert.equal(st.view('b').data.ver, '1');
});

test('qp-web restart (new web_instance) restarts ver ordering: ver 1 after ver 50 is accepted', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  assert.equal(st.accept(st.beginFetch('k'), env('50'), '"e"'), s.ACCEPTED);
  st.onHello(hello({ web_instance: 'w2' }));
  assert.equal(st.writesLocked, true);
  const t = st.beginFetch('k');
  assert.equal(t.etag, null);
  assert.equal(st.accept(t, env('1', false, { web_instance: 'w2' })), s.ACCEPTED);
  assert.equal(st.view('k').state, 'LIVE');
  assert.equal(st.view('k').data.ver, '1');
});

test('cache_epoch change also restarts ver ordering; same epoch keeps it', () => {
  const st = new s.ViewStore();
  st.onHello(hello());
  st.accept(st.beginFetch('k'), env('9'), null);
  st.onHello(hello());
  assert.equal(st.accept(st.beginFetch('k'), env('8')), s.DROP_VER);
  st.onHello(hello({ cache_epoch: '2' }));
  assert.equal(st.accept(st.beginFetch('k'), env('8', false, { cache_epoch: '2' })), s.ACCEPTED);
});
