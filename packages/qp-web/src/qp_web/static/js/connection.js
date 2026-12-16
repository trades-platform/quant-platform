// Browser <-> qp-web transport controller. One stream epoch at a time: every reconnect bumps the epoch, aborts the
// previous stream's in-flight view GETs and ignores their late answers.
import { CAPACITY_RETRY_MS, Watchdog, transportState } from './lib/sse.js';
import { validateEvent, validateMeta, validateViewMeta } from './lib/guards.js';
import { liveness } from './lib/liveness.js';
import { isSubscribable, viewPath } from './lib/viewkey.js';
import { DROP_FENCE } from './lib/store.js';

const META_POLL_MS = 5_000;
const TICK_MS = 1_000;
const SLEEP_GAP_MS = 5_000;
const HIDDEN_CLOSE_MS = 30_000;
const SSE_EVENTS = Object.freeze(['hello', 'upd', 'stale', 'link', 'job', 'fresh', 'ping', 'capacity']);

export function createConnection({ store, now = () => performance.now() }) {
  const wd = new Watchdog(now);
  const st = {
    meta: null, metaOk: null, streamAlive: false, capacity: false, everConnected: false,
    subsAccepted: false, clientId: null, rev: 0, jobs: new Map(),
  };
  const refs = new Map();
  const aborts = new Map();
  const listeners = new Set();
  let es = null;
  let epoch = 0;
  let retryTimer = null;
  let subTimer = null;
  let hiddenSince = null;
  let lastTick = now();

  const snapshot = () => {
    const transport = transportState(st);
    const lv = liveness({
      meta: st.meta, transport, streamDead: wd.streamDead(), execAgeMs: wd.execAgeMs(), subsAccepted: st.subsAccepted,
    });
    return {
      meta: st.meta, transport, live: lv.live, reason: lv.reason, execAgeMs: wd.execAgeMs(),
      webNowUs: wd.estimatedWebNowUs()?.toString() ?? null,
      writesLocked: store.writesLocked, capabilities: new Set(st.meta?.exec?.connected?.capabilities ?? []),
      jobs: [...st.jobs.values()], instance: store.instance,
    };
  };
  const publish = () => {
    const snap = snapshot();
    for (const fn of listeners) fn(snap);
  };

  async function pollMeta() {
    try {
      const resp = await fetch('/api/meta', { cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!resp.ok) throw new Error(String(resp.status));
      st.meta = validateMeta(await resp.json());
      st.metaOk = true;
    } catch {
      st.metaOk = false;
    }
    publish();
  }

  async function fetchView(key) {
    const myEpoch = epoch;
    aborts.get(key)?.abort();
    const ctl = new AbortController();
    aborts.set(key, ctl);
    const token = store.beginFetch(key);
    const headers = { Accept: 'application/json' };
    if (token.etag) headers['If-None-Match'] = token.etag;
    let resp;
    try {
      resp = await fetch(viewPath(key), { cache: 'no-store', headers, signal: ctl.signal });
    } catch {
      if (myEpoch === epoch) store.markFailed(key);
      return;
    }
    if (myEpoch !== epoch) return;
    if (resp.status === 304) {
      const ok = store.acceptNotModified(token, {
        cacheEpoch: resp.headers.get('QP-Cache-Epoch'),
        ver: resp.headers.get('QP-View-Ver'),
        stale: resp.headers.get('QP-Stale') === 'true' ? true : resp.headers.get('QP-Stale') === 'false' ? false : null,
      });
      if (ok === DROP_FENCE) setTimeout(() => fetchView(key), 200);
    } else if (resp.status === 200) {
      let doc = null;
      try {
        doc = await resp.json();
      } catch {
        doc = null;
      }
      if (myEpoch !== epoch) return;
      if (!doc || !validateViewMeta(doc.meta) || doc.meta.key !== key) {
        store.markFailed(key);
      } else if (store.accept(token, doc, resp.headers.get('ETag')) === DROP_FENCE) {
        setTimeout(() => fetchView(key), 200);
      }
    } else {
      store.markFailed(key);
      if (resp.status === 503) setTimeout(() => refs.has(key) && fetchView(key), 1_000);
    }
    publish();
  }

  function scheduleSubs() {
    clearTimeout(subTimer);
    st.subsAccepted = false;
    subTimer = setTimeout(syncSubs, 50);
  }

  async function syncSubs() {
    if (st.clientId === null) return;
    const keys = [...refs.keys()].filter(isSubscribable).sort();
    st.rev += 1;
    const myEpoch = epoch;
    try {
      const resp = await fetch('/api/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-QP-Web': '1' },
        body: JSON.stringify({ client_id: st.clientId, rev: String(st.rev), keys }),
      });
      if (myEpoch !== epoch) return;
      st.subsAccepted = resp.status === 200;
    } catch {
      st.subsAccepted = false;
    }
    publish();
  }

  function handle(name, raw, myEpoch) {
    if (myEpoch !== epoch) return;
    const data = validateEvent(name, raw);
    if (data === null) return;
    wd.feed(name, data);
    if (name === 'capacity') {
      st.capacity = true;
      st.streamAlive = false;
      es?.close();
      schedule(CAPACITY_RETRY_MS);
      publish();
      return;
    }
    st.capacity = false;
    st.streamAlive = true;
    st.everConnected = true;
    if (name === 'hello') {
      const prev = store.instance;
      store.onHello(data);
      st.clientId = data.client_id;
      if (prev === null || prev.cache_epoch !== data.cache_epoch || prev.boot_seq !== data.boot_seq) pollMeta();
      scheduleSubs();
      for (const key of refs.keys()) fetchView(key);
    } else if (name === 'stale') {
      store.onStale(data);
      const keys = data.all ? [...refs.keys()] : data.keys.filter((k) => refs.has(k));
      for (const key of keys) fetchView(key);
    } else if (name === 'upd') {
      if (store.onUpd(data)) fetchView(data.key);
    } else if (name === 'link') {
      pollMeta();
    } else if (name === 'job') {
      st.jobs.set(data.job_id, data);
    }
    publish();
  }

  function schedule(ms) {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, ms);
  }

  function connect() {
    clearTimeout(retryTimer);
    es?.close();
    epoch += 1;
    const myEpoch = epoch;
    for (const ctl of aborts.values()) ctl.abort();
    aborts.clear();
    st.streamAlive = false;
    st.subsAccepted = false;
    st.clientId = null;
    wd.reset();
    es = new EventSource('/api/events');
    for (const name of SSE_EVENTS) {
      es.addEventListener(name, (evt) => {
        let raw;
        try {
          raw = JSON.parse(evt.data);
        } catch {
          return;
        }
        handle(name, raw, myEpoch);
      });
    }
    es.onerror = () => {
      if (myEpoch !== epoch) return;
      es.close();
      st.streamAlive = false;
      publish();
      schedule(wd.nextBackoffMs());
    };
    publish();
  }

  function onTick() {
    const t = now();
    const gap = t - lastTick;
    lastTick = t;
    if (gap > SLEEP_GAP_MS || gap < 0) {
      store.bumpFence();
      connect();
      pollMeta();
      return;
    }
    if (st.streamAlive && wd.streamDead()) {
      st.streamAlive = false;
      connect();
    }
    if (hiddenSince !== null && t - hiddenSince > HIDDEN_CLOSE_MS && es !== null) {
      es.close();
      es = null;
      st.streamAlive = false;
    }
    publish();
  }

  function onVisibility() {
    if (document.visibilityState === 'hidden') {
      hiddenSince = now();
      return;
    }
    hiddenSince = null;
    store.bumpFence();
    connect();
    pollMeta();
  }

  function start() {
    document.addEventListener('visibilitychange', onVisibility);
    setInterval(onTick, TICK_MS);
    setInterval(() => {
      if (!st.streamAlive || st.meta === null) pollMeta();
    }, META_POLL_MS);
    pollMeta();
    connect();
  }

  return {
    store,
    start,
    pollMeta,
    snapshot,
    subscribe(fn) {
      listeners.add(fn);
      fn(snapshot());
      return () => listeners.delete(fn);
    },
    useKey(key) {
      const n = refs.get(key) ?? 0;
      refs.set(key, n + 1);
      store.addSub(key);
      if (n === 0) {
        if (isSubscribable(key)) scheduleSubs();
        fetchView(key);
      }
      return () => {
        const m = (refs.get(key) ?? 1) - 1;
        store.removeSub(key);
        if (m <= 0) {
          refs.delete(key);
          aborts.get(key)?.abort();
          if (isSubscribable(key)) scheduleSubs();
        } else {
          refs.set(key, m);
        }
      };
    },
    refetch(key) {
      store.bumpFence([key]);
      return fetchView(key);
    },
    view(key) {
      return store.view(key, snapshot().live);
    },
  };
}
