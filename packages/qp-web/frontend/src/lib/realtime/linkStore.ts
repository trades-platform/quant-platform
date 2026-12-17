// Low-frequency LinkStore for useSyncExternalStore (§4.4).
// Never contains clock age or 1s ticks; notifies only on substantive state transitions.

import type { VerStr } from '@/lib/num';
import type { ExecLifecycleState, ExecLinkState, HelloEvent, MetaDoc } from '@/types/wire';
import type { UiTransportKind } from './watchdog';

export interface LinkSnap {
  readonly hello: HelloEvent | null;
  readonly meta: MetaDoc | null;
  readonly execState: ExecLinkState | null;
  readonly lifecycle: ExecLifecycleState | null;
  readonly transport: UiTransportKind;
  readonly live: boolean;
  readonly liveReason: string | null;
  readonly writesLocked: boolean;
  readonly capabilities: ReadonlySet<string>;
  readonly subsAccepted: boolean;
  readonly subsAcceptedRev: VerStr | null;
  readonly fatalHostError: string | null;
}

const EMPTY_CAPS: ReadonlySet<string> = Object.freeze(new Set<string>());

function sameCaps(a: ReadonlySet<string>, b: ReadonlySet<string>): boolean {
  if (a === b) return true;
  if (a.size !== b.size) return false;
  for (const x of a) {
    if (!b.has(x)) return false;
  }
  return true;
}

function sameLinkSnap(a: LinkSnap, b: LinkSnap): boolean {
  return (
    a.hello === b.hello &&
    a.meta === b.meta &&
    a.execState === b.execState &&
    a.lifecycle === b.lifecycle &&
    a.transport === b.transport &&
    a.live === b.live &&
    a.liveReason === b.liveReason &&
    a.writesLocked === b.writesLocked &&
    a.subsAccepted === b.subsAccepted &&
    a.subsAcceptedRev === b.subsAcceptedRev &&
    a.fatalHostError === b.fatalHostError &&
    sameCaps(a.capabilities, b.capabilities)
  );
}

export class LinkStore {
  private readonly listeners = new Set<() => void>();
  private snap: LinkSnap = Object.freeze({
    hello: null,
    meta: null,
    execState: null,
    lifecycle: null,
    transport: 'connecting',
    live: false,
    liveReason: 'CONNECTING',
    writesLocked: false,
    capabilities: EMPTY_CAPS,
    subsAccepted: false,
    subsAcceptedRev: null,
    fatalHostError: null,
  });

  subscribe = (cb: () => void): (() => void) => {
    this.listeners.add(cb);
    return () => this.listeners.delete(cb);
  };

  getSnapshot = (): LinkSnap => this.snap;

  update(next: LinkSnap): boolean {
    const frozen = Object.freeze(next);
    if (sameLinkSnap(this.snap, frozen)) return false;
    this.snap = frozen;
    for (const fn of this.listeners) fn();
    return true;
  }
}
