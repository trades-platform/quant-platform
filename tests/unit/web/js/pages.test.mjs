import { test } from 'node:test';
import assert from 'node:assert/strict';

const js = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/${p}`, import.meta.url).href;
const common = await import(js('pages/common.js'));
const strategies = await import(js('pages/strategies.js'));
const lv = await import(js('lib/liveness.js'));
const { Num } = await import(js('ui/num.js'));

const liveView = (data = {}) => ({ state: 'LIVE', data, meta: {} });
const RI = liveView({ lifecycle: { state: 'RUNNING' } });
const views = (over = {}) => ({ runtime_info: RI, risk_and_queues: liveView({ pauses: [] }), operations: liveView({ items: [] }), ...over });
const snap = (over = {}) => ({
  writesLocked: false, live: true, transport: 'stream', capabilities: new Set(['scoped_writes', 'pause_cancel_open']),
  meta: { exec: { state: 'live', connected: { lifecycle_state: 'RUNNING' } } }, ...over,
});
const UNREADY = {
  NOT_LOADED: { state: 'NOT_LOADED', data: undefined, meta: null },
  ERROR: { state: 'ERROR', data: undefined, meta: null },
  STALE: { state: 'STALE', data: { lifecycle: { state: 'RUNNING' } }, meta: {} },
};

test('GLOBAL pause: enabled only when runtime_info, risk_and_queues and operations are all LIVE', () => {
  assert.equal(common.pauseBlock(snap(), views(), 'GLOBAL'), null);
  assert.equal(common.pauseBlock(snap(), views(), 'GLOBAL', { cancel: true }), null);
  for (const name of lv.SAFETY_VIEWS) {
    for (const [state, v] of Object.entries(UNREADY)) {
      const why = common.pauseBlock(snap(), views({ [name]: v }), 'GLOBAL');
      assert.equal(typeof why, 'string', `${name} ${state}`);
      assert.ok(why.includes(lv.SAFETY_VIEW_TEXT[name]), `${name} ${state}: ${why}`);
    }
  }
  // A missing view entry counts as never loaded.
  assert.match(common.pauseBlock(snap(), { runtime_info: RI }, 'GLOBAL'), /风控与暂停视图未就绪/);
});

test('GLOBAL pause stays blocked when the page is not live even though the welcome frame says RUNNING', () => {
  const stale = { runtime_info: UNREADY.STALE, risk_and_queues: UNREADY.STALE, operations: UNREADY.STALE };
  assert.match(common.pauseBlock(snap({ live: false }), stale, 'GLOBAL'), /已过期/);
});

test('an explicit narrow-scope pause may still be sent from a stale page; invalid scopes are refused', () => {
  const stale = views({ risk_and_queues: UNREADY.STALE, operations: UNREADY.ERROR, runtime_info: UNREADY.STALE });
  assert.equal(common.pauseBlock(snap({ live: false }), stale, 'ACCOUNT:a1'), null);
  assert.match(common.pauseBlock(snap(), views(), 'GLOBALX'), /范围无效/);
});

test('writes take the lifecycle from runtime_info only, never from the welcome frame', () => {
  assert.equal(lv.gatingLifecycle(RI), 'RUNNING');
  assert.equal(lv.gatingLifecycle(UNREADY.NOT_LOADED), null);
  for (const v of [UNREADY.NOT_LOADED, UNREADY.ERROR]) {
    assert.match(common.writeBlock(snap(), v), /生命周期未知/);
    assert.match(common.writeBlock(snap(), v, { allowStale: true }), /生命周期未知/);
  }
  assert.match(common.writeBlock(snap(), UNREADY.STALE), /运行信息已过期/);
  assert.equal(common.writeBlock(snap(), UNREADY.STALE, { allowStale: true }), null);
  assert.match(common.writeBlock(snap(), liveView({ lifecycle: { state: 'STOPPING' } })), /停机中/);
  assert.equal(common.writeBlock(snap(), RI), null);
  assert.equal(common.writeBlock(snap(), RI, { views: views() }), null);
  assert.match(common.writeBlock(snap(), RI, { views: views({ operations: UNREADY.ERROR }) }), /长动作视图读取失败/);
});

test('strategy sub-ledger renders every *_e4 field through <Num kind="e4">', () => {
  const row = { account_id: 'a1', book: 'b1', settled_cash_e4: '123456789', reserved_cash_e4: '0', realized_pnl_e4: '-15000' };
  const e4 = strategies.LEDGER_CASH_COLS.filter((c) => c.key.endsWith('_e4'));
  assert.deepEqual(e4.map((c) => c.key), ['settled_cash_e4', 'reserved_cash_e4', 'realized_pnl_e4']);
  for (const col of e4) {
    const vnode = col.render(row);
    assert.equal(vnode.type, Num, col.key);
    assert.deepEqual(vnode.props, { kind: 'e4', v: row[col.key] }, col.key);
    assert.equal(col.num, true);
  }
});

const overview = await import(js('pages/overview.js'));
const { ConfirmDialog } = await import(js('ui/dialog.js'));

function findAll(node, type, out = []) {
  if (Array.isArray(node)) {
    for (const n of node) findAll(n, type, out);
  } else if (node && typeof node === 'object' && 'props' in node) {
    if (node.type === type) out.push(node);
    findAll(node.props.children, type, out);
  }
  return out;
}

const platform = (views, dlg = null) => overview.PlatformView({
  snap: snap(), views, dlg, setDlg: () => {}, note: null, start: () => {}, shutdown: () => {},
});

test('overview subscribes every safety view a GLOBAL write needs', () => {
  for (const name of lv.SAFETY_VIEWS) assert.ok(overview.OVERVIEW_VIEWS.includes(name), name);
});

test('overview GLOBAL shutdown: button and dialog are gated like /control', () => {
  const ok = platform(views(), 'shutdown');
  assert.equal(findAll(ok, common.ActionButton)[0].props.block, null);
  assert.equal(findAll(ok, ConfirmDialog)[0].props.blockedWhy, null);
  for (const name of lv.SAFETY_VIEWS.filter((n) => n !== 'runtime_info')) {
    for (const [state, v] of Object.entries(UNREADY)) {
      const tree = platform(views({ [name]: v }), 'shutdown');
      const block = findAll(tree, common.ActionButton)[0].props.block;
      assert.ok(typeof block === 'string' && block.includes(lv.SAFETY_VIEW_TEXT[name]), `${name} ${state}: ${block}`);
      assert.equal(findAll(tree, ConfirmDialog)[0].props.blockedWhy, block, `${name} ${state}`);
    }
  }
});

test('overview lifecycle comes from runtime_info only: no shutdown button from the welcome frame', () => {
  for (const v of [UNREADY.NOT_LOADED, UNREADY.ERROR]) {
    const tree = platform(views({ runtime_info: v }));
    assert.equal(overview.platformGate(snap(), views({ runtime_info: v })).life, null);
    assert.deepEqual(findAll(tree, common.ActionButton), []);
  }
  assert.match(overview.platformGate(snap(), views({ runtime_info: UNREADY.STALE })).block, /已过期|未就绪/);
});
