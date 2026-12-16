// Browser <-> qp-web transport: SSE stream with watchdog/backoff and /api/meta polling.
import { CAPACITY_RETRY_MS, Watchdog, transportState } from './lib/sse.js';

const META_POLL_MS = 5_000;
const SSE_EVENTS = Object.freeze(['hello', 'upd', 'stale', 'link', 'job', 'fresh', 'ping', 'capacity']);

export function startConnection({ store, onChange, now = () => performance.now() }) {
  const watchdog = new Watchdog(now);
  const state = { meta: null, metaOk: false, streamAlive: false, capacity: false };
  let es = null;
  let retryTimer = null;

  const publish = () => {
    onChange({
      meta: state.meta,
      transport: transportState(state),
      l2AgeMs: state.streamAlive ? watchdog.l2AgeMs() : null,
      writesLocked: store.writesLocked,
    });
  };

  const pollMeta = async () => {
    try {
      const resp = await fetch('/api/meta', { cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!resp.ok) throw new Error(`meta ${resp.status}`);
      state.meta = await resp.json();
      state.metaOk = true;
    } catch {
      state.metaOk = false;
    }
    publish();
  };

  const schedule = (ms) => {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, ms);
  };

  const handle = (name, data) => {
    watchdog.feed(name, data);
    if (name === 'capacity') {
      state.capacity = true;
      state.streamAlive = false;
      es?.close();
      schedule(CAPACITY_RETRY_MS);
      publish();
      return;
    }
    state.capacity = false;
    state.streamAlive = true;
    if (name === 'hello') store.onHello(data);
    else if (name === 'stale') store.onStale(data);
    else if (name === 'upd') store.onUpd(data);
    publish();
  };

  function connect() {
    es?.close();
    es = new EventSource('/api/events');
    for (const name of SSE_EVENTS) {
      es.addEventListener(name, (evt) => {
        let data;
        try {
          data = JSON.parse(evt.data);
        } catch {
          return;
        }
        handle(name, data);
      });
    }
    es.onerror = () => {
      es.close();
      state.streamAlive = false;
      publish();
      schedule(watchdog.nextBackoffMs());
    };
  }

  setInterval(() => {
    if (state.streamAlive && watchdog.streamDead()) state.streamAlive = false;
    pollMeta();
  }, META_POLL_MS);

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      store.bumpFence();
      pollMeta();
    }
  });

  pollMeta();
  connect();
}
