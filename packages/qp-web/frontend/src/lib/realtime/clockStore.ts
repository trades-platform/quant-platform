// 1s-tick ClockStore for leaf components only (FreshnessTicker, UnknownStopwatch, ResumeDialog expiry).

import type { UsStr } from '@/lib/num';

export interface ClockSnap {
  readonly webNowUs: UsStr | null;
  readonly execAgeMs: number | null;
}

export class ClockStore {
  private readonly listeners = new Set<() => void>();
  private snap: ClockSnap = Object.freeze({ webNowUs: null, execAgeMs: null });

  subscribe = (cb: () => void): (() => void) => {
    this.listeners.add(cb);
    return () => this.listeners.delete(cb);
  };

  getSnapshot = (): ClockSnap => this.snap;

  update(webNowUs: UsStr | null, execAgeMs: number | null): boolean {
    if (this.snap.webNowUs === webNowUs && this.snap.execAgeMs === execAgeMs) return false;
    this.snap = Object.freeze({ webNowUs, execAgeMs });
    for (const fn of this.listeners) fn();
    return true;
  }
}
