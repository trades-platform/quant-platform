// EventSource wrapper for /api/events. Validates every SSE frame through lib/api guards
// before delivering to the engine; malformed or unknown frames are silently dropped.

import { parseApiJson, validateEvent } from '@/lib/api';
import type { SseEventMap, SseEventName } from '@/types/wire';

export const SSE_EVENT_NAMES: readonly SseEventName[] = Object.freeze([
  'hello',
  'upd',
  'stale',
  'fresh',
  'ping',
  'link',
  'job',
  'capacity',
]);

export interface EventSourceLike {
  addEventListener(type: string, listener: (evt: Event) => void): void;
  close(): void;
  onerror: ((evt: Event) => void) | null;
}

export type EventSourceFactory = (url: string) => EventSourceLike;

export interface SseHandlers {
  readonly onEvent: <K extends SseEventName>(name: K, data: SseEventMap[K]) => void;
  readonly onError: () => void;
}

export function defaultEventSourceFactory(url: string): EventSourceLike {
  return new EventSource(url);
}

export class SseConnection {
  private readonly url: string;
  private readonly factory: EventSourceFactory;
  private readonly handlers: SseHandlers;
  private es: EventSourceLike | null = null;
  private gen = 0;

  constructor(
    handlers: SseHandlers,
    opts: { url?: string; factory?: EventSourceFactory } = {},
  ) {
    this.handlers = handlers;
    this.url = opts.url ?? '/api/events';
    this.factory = opts.factory ?? defaultEventSourceFactory;
  }

  get isOpen(): boolean {
    return this.es !== null;
  }

  open(): void {
    this.close();
    const myGen = this.gen;
    const es = this.factory(this.url);
    this.es = es;

    for (const name of SSE_EVENT_NAMES) {
      es.addEventListener(name, (rawEvt: Event) => {
        if (myGen !== this.gen) return;
        const msg = rawEvt as MessageEvent<string>;
        const parsed = parseApiJson(msg.data);
        const valid = validateEvent(name, parsed);
        if (valid !== null) {
          this.handlers.onEvent(name, valid);
        }
      });
    }

    es.onerror = () => {
      if (myGen !== this.gen) return;
      this.handlers.onError();
    };
  }

  close(): void {
    this.gen += 1;
    if (this.es !== null) {
      this.es.onerror = null;
      this.es.close();
      this.es = null;
    }
  }
}
