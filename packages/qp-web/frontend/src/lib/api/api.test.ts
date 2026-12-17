import { describe, expect, it, vi } from 'vitest';

import {
  classifyApiError,
  getView,
  isSubscribable,
  postJson,
  validateEvent,
  validateMeta,
  validateViewMeta,
  viewKey,
  viewPath,
  viewPriority,
  type FetchLike,
} from './index';

const H32 = 'a'.repeat(32);
const H64 = 'b'.repeat(64);

function sampleMeta(over: Record<string, unknown> = {}) {
  return {
    web: {
      web_instance: H32,
      build_id: H64,
      started_us: '1',
      server_us: '2',
      sse_clients: '0',
      sse_clients_max: '4',
      cache_entries: '0',
      exec_reconnects: '0',
    },
    expected: { env: 'sim', execution_group: 'g', db_id: null },
    exec: {
      state: 'live',
      cache_epoch: '1',
      exec_fresh_us: '2',
      observed_boot_seq: '3',
      start: { allowed: false, reason: 'RUNNING' },
      connected: {
        env: 'sim',
        execution_group: 'g',
        db_id: H32,
        boot_seq: '3',
        capabilities: ['scoped_writes'],
      },
      last_known: null,
    },
    launch: null,
    ...over,
  };
}

describe('lib/api viewKey & golden parity', () => {
  it('matches Python qp_web.views.canonical_key byte-for-byte', () => {
    expect(viewKey('runtime_info')).toBe('runtime_info');
    expect(viewKey('activity', { kind: 'orders', account_id: 'a1' })).toBe('activity?account_id=a1&kind=orders');
    expect(viewKey('x', { q: "a b!'()*~._-/" })).toBe('x?q=a%20b%21%27%28%29%2A~._-%2F');
    expect(viewKey('x', { b: true, f: false, n: null, u: undefined })).toBe('x?b=true&f=false');
    expect(viewKey('audit_tail', { scope: 'BOOK:alpha_1:main' })).toBe('audit_tail?scope=BOOK%3Aalpha_1%3Amain');
    expect(viewKey('resume_preview', { pause_ver: '2', pause_id: 'p-1' })).toBe(
      'resume_preview?pause_id=p-1&pause_ver=2',
    );
    expect(viewPath('a?b=1')).toBe('/api/views/a?b=1');
  });

  it('mirrors server subscribability and priority registry', () => {
    expect(isSubscribable('barriers')).toBe(true);
    expect(isSubscribable('activity?kind=orders')).toBe(true);
    expect(isSubscribable('activity?before=5&kind=orders')).toBe(false);
    expect(isSubscribable('activity?after=5&kind=orders')).toBe(false);
    expect(isSubscribable('config_blob?kind=spec&sha256=x')).toBe(false);
    expect(isSubscribable('strategy_generations?strategy_id=s')).toBe(false);
    expect(viewPriority('runtime_info')).toBe('P0');
    expect(viewPriority('resume_preview?pause_id=p&pause_ver=1')).toBe('P1');
    expect(viewPriority('audit_tail')).toBe('P2');
  });
});

describe('lib/api guards', () => {
  it('validateMeta rejects numbers in int positions, identity mismatch, and impossible states', () => {
    expect(validateMeta(sampleMeta())).not.toBeNull();
    const m1 = sampleMeta();
    (m1.web as Record<string, unknown>)['sse_clients'] = 0;
    expect(validateMeta(m1)).toBeNull();

    const m2 = sampleMeta();
    (m2.exec.connected as Record<string, unknown>)['env'] = 'prod';
    expect(validateMeta(m2)).toBeNull();

    const m3 = sampleMeta();
    (m3.exec as Record<string, unknown>)['state'] = 'lost';
    expect(validateMeta(m3)).toBeNull();

    const m4 = sampleMeta();
    (m4.exec as Record<string, unknown>)['state'] = 'weird';
    expect(validateMeta(m4)).toBeNull();
  });

  it('validateEvent and validateViewMeta reject unknown/malformed payloads', () => {
    expect(validateEvent('nope', {})).toBeNull();
    expect(validateEvent('upd', { key: 'k', ver: 1, cache_epoch: '1' })).toBeNull();
    expect(validateEvent('upd', { key: 'k', ver: '1', cache_epoch: '1' })).not.toBeNull();
    expect(validateEvent('fresh', { web_now_us: '-0', exec_fresh_us: null })).toBeNull();
    expect(validateEvent('stale', { all: true })).not.toBeNull();
    expect(validateEvent('stale', { keys: [1] })).toBeNull();
    expect(
      validateViewMeta({
        key: 'k',
        web_instance: H32,
        cache_epoch: '1',
        ver: '1',
        as_of_us: null,
        age_ms: null,
        stale: 'no',
        stale_reason: null,
      }),
    ).toBe(false);
  });
});

describe('lib/api http & error classification', () => {
  it('getView sends If-None-Match / QP-Read and parses 304 headers', async () => {
    const spy = vi.fn<FetchLike>(async (_url, init) => {
      const h = init?.headers as Record<string, string>;
      expect(h['If-None-Match']).toBe('"abc"');
      expect(h['QP-Read']).toBe('fresh');
      expect(init?.cache).toBe('no-store');
      return new Response(null, {
        status: 304,
        headers: {
          etag: '"abc"',
          'qp-cache-epoch': '2',
          'qp-view-ver': '7',
          'qp-as-of-us': '1000000',
          'qp-stale': 'true',
        },
      });
    });

    const reply = await getView('/api/views/resume_preview', { etag: '"abc"', fresh: true }, spy);
    expect(reply).toEqual({
      kind: 'not-modified',
      status: 304,
      etag: '"abc"',
      headers: { cacheEpoch: '2', ver: '7', asOfUs: '1000000', stale: true },
    });
  });

  it('postJson enforces X-QP-Web: 1, cache: no-store, rejects JS numbers, and never retries', async () => {
    const spy = vi.fn<FetchLike>(async () => {
      throw new Error('network down');
    });
    const res = await postJson('/api/actions/pause', { scope_key: 'GLOBAL' }, undefined, spy);
    expect(res).toEqual({ http: null, env: null });
    expect(spy).toHaveBeenCalledTimes(1);
    const firstCall = spy.mock.calls[0];
    expect(firstCall).toBeDefined();
    const init = firstCall?.[1];
    expect(init?.cache).toBe('no-store');
    expect((init?.headers as Record<string, string>)['X-QP-Web']).toBe('1');
    await expect(postJson('/api/actions/pause', { bad: 123 }, undefined, spy)).rejects.toThrow(TypeError);
  });

  it('classifyApiError maps §4.3 status codes accurately', () => {
    expect(classifyApiError(421, { origin: 'web', code: 'E_BAD_HOST' }).fatalStop).toBe(true);
    expect(classifyApiError(403, { origin: 'web', code: 'E_BAD_ORIGIN' }).kind).toBe('CLIENT_BUG');
    expect(classifyApiError(415, { origin: 'web', code: 'E_CONTENT_TYPE' }).kind).toBe('CLIENT_BUG');
    const pending = classifyApiError(503, { origin: 'web', code: 'E_VIEW_PENDING' }, '2');
    expect(pending.kind).toBe('VIEW_PENDING');
    expect(pending.retryableRead).toBe(true);
    expect(pending.retryAfterMs).toBe(2000);
    expect(classifyApiError(409, { origin: 'web', code: 'E_STALE_BOOT' }).kind).toBe('START_CONFLICT');
    expect(classifyApiError(409, { origin: 'web', code: 'E_START_BLOCKED', reason: 'RUNNING' }).reason).toBe('RUNNING');
    expect(classifyApiError(501, { origin: 'web', code: 'E_LAUNCH_UNCONFIGURED' }).kind).toBe('UNCONFIGURED');
    expect(classifyApiError(501, { origin: 'web', code: 'E_CAPABILITY', capability: 'audit_receipt' }).kind).toBe(
      'CAPABILITY',
    );
  });
});
