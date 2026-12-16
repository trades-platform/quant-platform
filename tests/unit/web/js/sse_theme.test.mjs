import { test } from 'node:test';
import assert from 'node:assert/strict';

const lib = (p) => new URL(`../../../../packages/qp-web/src/qp_web/static/js/lib/${p}`, import.meta.url).href;
const sse = await import(lib('sse.js'));
const theme = await import(lib('theme.js'));
const kinds = await import(lib('status-kinds.js'));
const time = await import(lib('time.js'));

test('watchdog: stream liveness and qp-exec freshness use the estimated web clock', () => {
  let now = 0;
  const w = new sse.Watchdog(() => now);
  assert.equal(w.streamDead(), true);
  assert.equal(w.execStale(), true);
  w.feed('fresh', { web_now_us: '1000000000', exec_fresh_us: '999000000' });
  assert.equal(w.streamDead(), false);
  assert.equal(w.execAgeMs(), 1000);
  assert.equal(w.execStale(), false);
  now = 4500;
  assert.equal(w.execAgeMs(), 5500);
  assert.equal(w.execStale(), true);
  now = 4000;
  w.feed('ping', { web_now_us: '1000004000', exec_fresh_us: '1000003000' });
  assert.equal(w.execStale(), false);
  now = 4000 + sse.STREAM_DEAD_MS + 1;
  assert.equal(w.streamDead(), true);
  w.feed('link', { state: 'lost', exec_fresh_us: null });
  assert.equal(w.execAgeMs(), null);
  assert.equal(w.execStale(), true);
});

test('backoff 1 -> 2 -> 5 s, reset by hello', () => {
  const w = new sse.Watchdog(() => 0);
  assert.deepEqual([w.nextBackoffMs(), w.nextBackoffMs(), w.nextBackoffMs(), w.nextBackoffMs()], [1000, 2000, 5000, 5000]);
  w.feed('hello', {});
  assert.equal(w.nextBackoffMs(), 1000);
});

test('transport states never claim qp-exec is down when only the console is', () => {
  assert.equal(sse.transportState({ streamAlive: true, metaOk: false, capacity: false }), 'stream');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: true, capacity: false }), 'no_stream');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: true, capacity: true }), 'capacity');
  assert.equal(sse.transportState({ streamAlive: false, metaOk: false, capacity: false }), 'console_down');
});

test('theme registry: fixed ids, html root only, cross-tab sync', () => {
  const attrs = {};
  const root = { setAttribute: (k, v) => { attrs[k] = v; } };
  const mem = new Map();
  const storage = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) };
  assert.equal(theme.applyTheme('porcelain-slate', { root, storage }), 'porcelain-slate');
  assert.equal(attrs['data-theme'], 'porcelain-slate');
  assert.equal(theme.storedTheme(storage), 'porcelain-slate');
  for (const bad of ['dark', 'light', '', null, 'x']) assert.equal(theme.applyTheme(bad, { root, storage }), 'warm-minimal');
  assert.equal(theme.applyDensity('compact', { root, storage }), 'compact');
  assert.equal(attrs['data-density'], 'compact');
  assert.equal(theme.applyDensity('huge', { root, storage }), 'standard');
  const throwing = { getItem: () => { throw new Error('denied'); }, setItem: () => { throw new Error('denied'); } };
  assert.equal(theme.storedTheme(throwing), 'warm-minimal');
  assert.equal(theme.applyTheme('warm-oat-gold', { root, storage: throwing }), 'warm-oat-gold');
});

test('six status kinds are mutually distinct; obs mapping never yields OK for unknown input', () => {
  const defs = Object.values(kinds.STATUS_KINDS);
  assert.equal(defs.length, 6);
  for (const field of ['glyph', 'label', 'border']) assert.equal(new Set(defs.map((d) => d[field])).size, 6, field);
  assert.equal(kinds.obsKind('OK'), 'OK');
  assert.equal(kinds.obsKind('ok'), 'UNOBSERVED');
  assert.equal(kinds.obsKind(undefined), 'UNOBSERVED');
  const ph = Object.values(kinds.PLACEHOLDER_KINDS);
  assert.equal(new Set(ph).size, ph.length);
  assert.ok(!ph.includes('\u2014') && !ph.includes('0'));
  assert.deepEqual(Object.keys(kinds.EXEC_LINK_STATE_LABELS), ['connecting', 'live', 'unresponsive', 'lost', 'stopped_clean', 'not_running']);
  assert.equal(kinds.envKind('PROD'), 'prod');
  assert.equal(kinds.envKind('sim'), 'sim');
  assert.equal(kinds.envKind('uat'), 'other');
});

test('timestamps in market timezone, exact milliseconds', () => {
  assert.equal(time.fmtTsUs('1765872123456789'), '2025-12-16 16:02:03.456');
  assert.equal(time.fmtTsUs(null), '\u2014');
  assert.equal(time.usToMs('1765872123456789'), 1765872123456);
  assert.equal(time.diffUsToMs('2000', '1000'), 1);
  assert.equal(time.diffUsToMs('1000', '2000'), 0);
  assert.equal(time.fmtAgeMs(812), '0.8s');
  assert.equal(time.fmtAgeMs(12_000), '12s');
  assert.equal(time.fmtAgeMs(185_000), '3m 05s');
  assert.equal(time.fmtAgeMs(7_260_000), '2h 01m');
  assert.equal(time.fmtStopwatchMs(65_400), '01:05');
});
