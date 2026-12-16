import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const r = await import(lib('router.js'));

test('8 route groups', () => {
  const cases = [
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
    ['/control', 'control', {}],
  ];
  for (const [path, name, params] of cases) assert.deepEqual(r.matchRoute(path), { name, params }, path);
});

test('"new" disambiguation', () => {
  assert.deepEqual(r.matchRoute('/strategies/@new'), { name: 'strategy', params: { strategyId: 'new' } });
  assert.deepEqual(r.matchRoute('/strategies/@new/deploy'), { name: 'strategy-deploy', params: { strategyId: 'new' } });
  assert.deepEqual(r.matchRoute('/strategies/new/deploy'), { name: 'strategy-deploy', params: { strategyId: 'new' } });
  assert.deepEqual(r.matchRoute('/strategies/@alpha'), { name: 'strategy', params: { strategyId: 'alpha' } });
  assert.deepEqual(r.matchRoute('/strategies/%6Eew'), { name: 'strategy', params: { strategyId: 'new' } });
  assert.equal(r.strategyHref('new'), '/strategies/@new');
  assert.equal(r.strategyHref('alpha.v2-x'), '/strategies/alpha.v2-x');
  assert.equal(r.strategyDeployHref('new'), '/strategies/@new/deploy');
  assert.equal(r.STRATEGY_NEW_HREF, '/strategies/new');
  for (const id of ['new', 'alpha_1', 'A', 'x.y-z']) {
    const href = r.strategyHref(id);
    assert.deepEqual(r.matchRoute(href), { name: 'strategy', params: { strategyId: id } }, id);
    assert.deepEqual(r.matchRoute(`${href}/deploy`), { name: 'strategy-deploy', params: { strategyId: id } }, id);
  }
});

test('invalid ids and unknown paths are not-found', () => {
  for (const p of [
    '/strategies/1abc', '/strategies/@', '/strategies/@@x', '/strategies/a/b', '/strategies/a/deploy/x',
    '/strategies/%E0%A4%A', '/strategies/' + 'a'.repeat(65), '/accounts/ACC', '/accounts/a/b', '/orders/x',
    '/api/meta', '/api', '/static/x.js', '/nope', '//evil',
  ]) {
    assert.equal(r.matchRoute(p).name, 'not-found', p);
  }
  assert.throws(() => r.strategyHref('1bad'), TypeError);
  assert.throws(() => r.accountHref('Bad'), TypeError);
  assert.equal(r.accountHref('acc_a'), '/accounts/acc_a');
});

test('nav sections', () => {
  assert.equal(r.sectionOf('strategy-deploy'), 'strategies');
  assert.equal(r.sectionOf('account'), 'accounts');
  assert.equal(r.sectionOf('not-found'), null);
  assert.deepEqual(r.NAV.map((n) => n.href), ['/', '/strategies', '/orders', '/accounts', '/modules', '/control']);
});
