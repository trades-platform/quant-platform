// Test-only RealtimeEngine wired to in-memory view fixtures: GET /api/views/<key> answers from `views`
// (canonical key → data), /api/meta and /api/subscriptions succeed, and the fake SSE stream says hello so
// slots become live exactly as in the browser. Bodies use Response.json (no hand-rolled serialisation).

import type { FetchLike } from '@/lib/api';
import { wireJson } from '@/lib/json';
import { RealtimeEngine, type EventSourceLike } from '@/lib/realtime';
import type { MetaDoc } from '@/types/wire';

export const FX_INSTANCE = 'f'.repeat(32);
const FX_BUILD = 'e'.repeat(64);
export const FX_NOW_US = '1765951234567000';

class FixtureEventSource implements EventSourceLike {
  readonly listeners = new Map<string, ((evt: Event) => void)[]>();
  onerror: ((evt: Event) => void) | null = null;

  addEventListener(type: string, listener: (evt: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  emit(type: string, payload: unknown): void {
    const evt = new MessageEvent<string>(type, { data: wireJson(payload) });
    for (const fn of this.listeners.get(type) ?? []) fn(evt);
  }

  close(): void {}
}

export function fixtureMeta(over: Partial<MetaDoc['exec']> = {}): MetaDoc {
  return {
    web: {
      web_ver: '0.1.0',
      web_instance: FX_INSTANCE,
      build_id: FX_BUILD,
      started_us: FX_NOW_US,
      server_us: FX_NOW_US,
      sse_clients: '1',
      sse_clients_max: '4',
      cache_entries: '3',
      exec_reconnects: '0',
    },
    expected: { env: 'sim', execution_group: 'FIXTURE', db_id: null },
    exec: {
      state: 'live',
      cache_epoch: '1',
      exec_fresh_us: FX_NOW_US,
      observed_boot_seq: '105',
      start: { allowed: false, reason: 'RUNNING' },
      connected: {
        env: 'sim',
        execution_group: 'FIXTURE',
        db_id: 'd'.repeat(32),
        boot_seq: '105',
        capabilities: ['scoped_writes', 'resume_preview'],
      },
      last_known: null,
      ...over,
    },
    launch: null,
  } as unknown as MetaDoc;
}

export interface FixtureEngine {
  readonly engine: RealtimeEngine;
  /** Canonical keys the engine fetched, in order. */
  readonly fetched: string[];
  /** Marks the stream live (hello). Call after mount so retained keys are fetched. */
  readonly hello: () => void;
}

export function fixtureEngine(
  views: Readonly<Record<string, unknown>>,
  opts: { meta?: MetaDoc; stale?: ReadonlySet<string>; other?: (url: string) => Response | null } = {},
): FixtureEngine {
  const sources: FixtureEventSource[] = [];
  const fetched: string[] = [];
  const fetchImpl: FetchLike = async (input) => {
    const url = String(input);
    if (url === '/api/meta') return Response.json(opts.meta ?? fixtureMeta());
    if (url === '/api/subscriptions') return Response.json({ rev: '1', keys_accepted: '1' });
    if (url.startsWith('/api/views/')) {
      const key = url.slice('/api/views/'.length);
      fetched.push(key);
      if (!(key in views)) return Response.json({ origin: 'web', code: 'E_BAD_KEY' }, { status: 400 });
      const stale = opts.stale?.has(key) ?? false;
      return Response.json({
        meta: {
          key,
          web_instance: FX_INSTANCE,
          cache_epoch: '1',
          boot_seq: '105',
          ver: '1',
          as_of_us: FX_NOW_US,
          age_ms: '5',
          stale,
          stale_reason: stale ? 'LAGGING' : null,
        },
        data: views[key],
      });
    }
    return opts.other?.(url) ?? Response.json({ origin: 'web', code: 'E_NOT_FOUND' }, { status: 404 });
  };
  const engine = new RealtimeEngine({
    fetchImpl,
    eventSourceFactory: () => {
      const es = new FixtureEventSource();
      sources.push(es);
      return es;
    },
    documentRef: null,
    scheduleRaf: null,
    subDebounceMs: 1,
  });
  return {
    engine,
    fetched,
    hello: () =>
      sources.at(-1)?.emit('hello', {
        web_instance: FX_INSTANCE,
        web_ver: '0.1.0',
        build_id: FX_BUILD,
        client_id: 'c1',
        cache_epoch: '1',
        boot_seq: '105',
        web_now_us: FX_NOW_US,
        exec_fresh_us: FX_NOW_US,
      }),
  };
}
