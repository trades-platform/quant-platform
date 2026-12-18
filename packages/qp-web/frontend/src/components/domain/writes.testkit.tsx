// Test-only harness: a RealtimeEngine wired to a fake EventSource and a routed fetch mock, so write-chain
// components can be exercised against a "live" link (hello received, subscriptions accepted, views ready).

import { act, render, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { expect, vi } from 'vitest';

import { RealtimeProvider } from '@/hooks/useRealtime';
import type { FetchLike } from '@/lib/api';
import { parseStoredJson, stringifyStoredJson } from '@/lib/json';
import type { DecStr, UsStr, VerStr } from '@/lib/num';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';
import type { HelloEvent, MetaDoc } from '@/types/wire';

export const H32 = 'a'.repeat(32);
export const H64 = 'b'.repeat(64);

export class FakeEventSource implements EventSourceLike {
  readonly listeners = new Map<string, ((evt: Event) => void)[]>();
  onerror: ((evt: Event) => void) | null = null;
  addEventListener(type: string, listener: (evt: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }
  emit(type: string, payload: unknown): void {
    const evt = { data: stringifyStoredJson(payload) } as MessageEvent<string>;
    for (const fn of this.listeners.get(type) ?? []) fn(evt);
  }
  close(): void {}
}

export function makeMeta(over: { exec?: Partial<MetaDoc['exec']>; capabilities?: readonly string[] } = {}): MetaDoc {
  return {
    web: {
      web_instance: H32,
      build_id: H64,
      started_us: '1' as UsStr,
      server_us: '1000000000' as UsStr,
      sse_clients: '1' as DecStr,
      sse_clients_max: '4' as DecStr,
      cache_entries: '0' as DecStr,
      exec_reconnects: '0' as DecStr,
    },
    expected: { env: 'sim', execution_group: 'g', db_id: null },
    exec: {
      state: 'live',
      cache_epoch: '1' as VerStr,
      exec_fresh_us: '999500000' as UsStr,
      observed_boot_seq: '7' as VerStr,
      start: { allowed: false, reason: 'EXEC_LIVE' },
      connected: {
        env: 'sim',
        execution_group: 'g',
        db_id: H32,
        boot_seq: '7' as VerStr,
        capabilities: [...(over.capabilities ?? ['scoped_writes', 'resume_preview', 'audit_receipt'])],
      },
      last_known: null,
      ...over.exec,
    },
    launch: null,
  };
}

export function makeHello(over: Partial<HelloEvent> = {}): HelloEvent {
  return {
    web_instance: H32,
    build_id: H64,
    client_id: 'c1',
    cache_epoch: '1' as VerStr,
    boot_seq: '7' as VerStr,
    web_now_us: '1000000000' as UsStr,
    exec_fresh_us: '999900000' as UsStr,
    ...over,
  };
}

export function json(body: unknown, status = 200): Response {
  return new Response(stringifyStoredJson(body), { status, headers: { 'content-type': 'application/json' } });
}

export interface Posted {
  readonly url: string;
  readonly body: Record<string, unknown>;
}

export interface HarnessOptions {
  meta?: MetaDoc;
  hello?: HelloEvent;
  views?: Record<string, unknown>;
  onPost?: (url: string, body: Record<string, unknown>) => Response | Promise<Response>;
  /** Non-view GET routes (e.g. `/api/accounts/onboard-state`); null falls through to 404. */
  onGet?: (url: string) => Response | null;
}

export interface Harness {
  readonly engine: RealtimeEngine;
  readonly fetch: ReturnType<typeof vi.fn<FetchLike>>;
  readonly posts: Posted[];
  readonly gets: string[];
  readonly views: Record<string, unknown>;
  meta: MetaDoc;
  onPost: (url: string, body: Record<string, unknown>) => Response | Promise<Response>;
  source: () => FakeEventSource;
}

/** Builds the engine and installs the same routed mock as `globalThis.fetch` (writes use the global fetch). */
export function createHarness(opts: HarnessOptions = {}): Harness {
  const sources: FakeEventSource[] = [];
  const posts: Posted[] = [];
  const gets: string[] = [];
  let ver = 0;
  const h: Partial<Harness> & { posts: Posted[]; gets: string[] } = {
    posts,
    gets,
    views: opts.views ?? {},
    meta: opts.meta ?? makeMeta(),
    onPost: opts.onPost ?? (() => json({ origin: 'exec', status: 'OK', result: null })),
  };
  const fetchMock = vi.fn<FetchLike>(async (input, init) => {
    const url = String(input);
    if (url === '/api/meta') return json(h.meta);
    const method = init?.method ?? 'GET';
    if (method === 'POST') {
      const body = parseStoredJson(String(init?.body ?? 'null')) as Record<string, unknown>;
      if (url === '/api/subscriptions') {
        return json({ rev: body['rev'], keys_accepted: String((body['keys'] as unknown[]).length) });
      }
      posts.push({ url, body });
      return (h.onPost as Harness['onPost'])(url, body);
    }
    if (url.startsWith('/api/views/')) {
      const key = url.slice('/api/views/'.length);
      gets.push(key);
      ver += 1;
      return json({
        meta: {
          key,
          web_instance: H32,
          cache_epoch: '1',
          boot_seq: '7',
          ver: String(ver),
          as_of_us: '1000000000',
          age_ms: '0',
          stale: false,
          stale_reason: null,
        },
        data: (h.views as Record<string, unknown>)[key] ?? {},
      });
    }
    const routed = opts.onGet?.(url) ?? null;
    if (routed !== null) {
      gets.push(url);
      return routed;
    }
    return json({ origin: 'web', forwarded: false, code: 'E_NOT_FOUND' }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  const engine = new RealtimeEngine({
    fetchImpl: fetchMock,
    eventSourceFactory: () => {
      const es = new FakeEventSource();
      sources.push(es);
      return es;
    },
    documentRef: null,
    scheduleRaf: null,
    subDebounceMs: 0,
    settledQuietMs: 0,
  });
  return Object.assign(h, {
    engine,
    fetch: fetchMock,
    source: () => {
      const es = sources.at(-1);
      if (!es) throw new Error('engine not started');
      return es;
    },
  }) as Harness;
}

/** Render inside the provider, deliver `hello`, and wait until subscriptions are accepted. */
export async function renderLive(h: Harness, ui: ReactNode, hello: HelloEvent = makeHello()) {
  const utils = render(<RealtimeProvider engine={h.engine}>{ui}</RealtimeProvider>);
  await waitFor(() => expect(h.engine.getLinkSnapshot().meta).not.toBeNull());
  act(() => h.source().emit('hello', hello));
  await waitFor(() => expect(h.engine.getLinkSnapshot().transport).toBe('stream'));
  return utils;
}

/** Wait for `key` to hold an accepted, ready snapshot. */
export async function untilReady(h: Harness, key: string) {
  await waitFor(() => {
    const slot = h.engine.getViewSnapshot(key);
    expect(slot.status).toBe('ready');
    expect(slot.subscription).toBe('accepted');
  });
}

export function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}
