// Client view store: per-key monotonic acceptance (ARCH-FINAL §5.2).
// Pure logic; no DOM, no network. Every integer field stays a decimal string.
import { cmpDec, isDecStr } from './decimal.js';

export const ACCEPTED = 'accepted';
export const DROP_INSTANCE = 'dropped:instance';
export const DROP_FENCE = 'dropped:fence';
export const DROP_VER = 'dropped:ver';
export const DROP_MALFORMED = 'dropped:malformed';

function newSlot() {
  return {
    data: undefined, meta: null, ver: null, stale: true, fence: 0, etag: null, subs: 0, status: 'empty',
    unconditional: true,
  };
}

export class ViewStore {
  constructor() {
    this.instance = null; // {web_instance, cache_epoch, build_id, boot_seq, client_id}
    this.pageBuildId = null;
    this.pageWebInstance = null;
    this.writesLocked = false;
    this.slots = new Map();
    this.listeners = new Set();
  }

  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  emit() {
    for (const fn of this.listeners) fn(this);
  }

  slot(key) {
    let s = this.slots.get(key);
    if (s === undefined) {
      s = newSlot();
      this.slots.set(key, s);
    }
    return s;
  }

  /** Page-local fence bump: the next GET for these keys must bypass If-None-Match. */
  bumpFence(keys = null) {
    const targets = keys === null ? [...this.slots.keys()] : keys;
    for (const k of targets) {
      const s = this.slot(k);
      s.fence += 1;
      s.unconditional = true;
    }
  }

  /**
   * Apply an SSE `hello`. A new web_instance/build_id versus the page that loaded
   * locks writes (stale JS against a hot-upgraded server). Any cache_epoch change
   * invalidates every slot.
   */
  onHello(hello) {
    if (this.pageBuildId === null) {
      this.pageBuildId = hello.build_id;
      this.pageWebInstance = hello.web_instance;
    } else if (hello.build_id !== this.pageBuildId || hello.web_instance !== this.pageWebInstance) {
      this.writesLocked = true;
    }
    const prev = this.instance;
    this.instance = { ...hello };
    const epochChanged =
      prev === null || prev.web_instance !== hello.web_instance || prev.cache_epoch !== hello.cache_epoch;
    if (epochChanged) {
      // ver is only ordered within one (web_instance, cache_epoch): a restarted qp-web starts again at 1.
      for (const s of this.slots.values()) {
        s.stale = true;
        s.etag = null;
        s.ver = null;
      }
    }
    this.bumpFence();
    this.emit();
    return { epochChanged, writesLocked: this.writesLocked };
  }

  /** `stale{keys}` / `stale{all:true}` mark immediately, before any GET. */
  onStale(evt) {
    const keys = evt.all === true ? null : (evt.keys ?? []);
    const targets = keys === null ? [...this.slots.keys()] : keys;
    for (const k of targets) this.slot(k).stale = true;
    this.bumpFence(targets);
    this.emit();
  }

  /** `upd{key, ver, cache_epoch}`: returns true when the key should be re-fetched. */
  onUpd(evt) {
    if (this.instance === null || evt.cache_epoch !== this.instance.cache_epoch) return false;
    const s = this.slots.get(evt.key);
    if (s === undefined || s.subs === 0) return false;
    if (!isDecStr(evt.ver)) return false;
    return s.ver === null || cmpDec(evt.ver, s.ver) > 0 || s.stale;
  }

  /** Token captured when a GET is issued; the first GET after a fence bump carries no If-None-Match. */
  beginFetch(key) {
    const s = this.slot(key);
    const token = { key, fence: s.fence, etag: s.unconditional ? null : s.etag };
    s.status = s.status === 'ready' ? 'refreshing' : 'loading';
    return token;
  }

  /** Accept a 200 view envelope `{meta, data}` under the §5.2 rules. */
  accept(token, envelope, etag = null) {
    const s = this.slot(token.key);
    const meta = envelope?.meta;
    if (meta === null || typeof meta !== 'object' || !isDecStr(meta.ver) || typeof meta.stale !== 'boolean') {
      return DROP_MALFORMED;
    }
    const inst = this.instance;
    if (inst === null || meta.web_instance !== inst.web_instance || meta.cache_epoch !== inst.cache_epoch) {
      return DROP_INSTANCE;
    }
    if (token.fence < s.fence) return DROP_FENCE;
    if (s.ver !== null && cmpDec(meta.ver, s.ver) < 0) return DROP_VER;
    s.data = envelope.data;
    s.meta = meta;
    s.ver = meta.ver;
    s.stale = meta.stale;
    s.etag = etag;
    s.unconditional = false;
    s.status = 'ready';
    this.emit();
    return ACCEPTED;
  }

  /**
   * 304: only valid for a conditional request issued in the current fence, and only when the response headers name
   * the same cache epoch and the same ver we hold. The stale bit comes from QP-Stale.
   */
  acceptNotModified(token, headers) {
    const s = this.slot(token.key);
    if (token.etag === null || token.fence < s.fence || s.ver === null) return DROP_FENCE;
    const inst = this.instance;
    if (inst === null || headers.cacheEpoch !== inst.cache_epoch) return DROP_INSTANCE;
    if (headers.ver !== s.ver) return DROP_VER;
    if (headers.stale !== true && headers.stale !== false) return DROP_MALFORMED;
    s.stale = headers.stale;
    s.status = 'ready';
    this.emit();
    return ACCEPTED;
  }

  /** Mark one key failed (HTTP error / pending) without touching other keys. */
  markFailed(key) {
    const s = this.slot(key);
    s.stale = true;
    s.status = s.meta === null ? 'error' : 'ready';
    this.emit();
  }

  addSub(key) {
    this.slot(key).subs += 1;
  }

  removeSub(key) {
    const s = this.slots.get(key);
    if (s !== undefined && s.subs > 0) s.subs -= 1;
  }

  subscribedKeys() {
    return [...this.slots.entries()].filter(([, s]) => s.subs > 0).map(([k]) => k).sort();
  }

  /**
   * Render state of one view. A slot that never loaded is NOT_LOADED (never an empty value); a loaded slot is STALE
   * when its own stale bit is set or when the page-wide liveness projection is not live.
   */
  view(key, globalLive = true) {
    const s = this.slots.get(key);
    if (s === undefined || s.meta === null) {
      return { state: s?.status === 'error' ? 'ERROR' : 'NOT_LOADED', data: undefined, meta: null };
    }
    return { state: s.stale || !globalLive ? 'STALE' : 'LIVE', data: s.data, meta: s.meta };
  }
}
