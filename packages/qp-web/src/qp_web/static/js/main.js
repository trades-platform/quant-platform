import { html, render } from './lib/preact.js';
import { ViewStore } from './lib/store.js';
import { applyDensity, applyTheme, storedDensity, storedTheme, syncAcrossTabs } from './lib/theme.js';
import { startConnection } from './connection.js';
import { App } from './ui/app.js';

// index.html pins the default light theme on <html> statically, so the first
// paint is light even before this module runs; here we only apply the stored preference.
applyTheme(storedTheme(), { persist: false });
applyDensity(storedDensity(), { persist: false });
syncAcrossTabs();

const store = new ViewStore();
const listeners = new Set();
let last = null;
startConnection({
  store,
  onChange: (conn) => {
    last = conn;
    for (const fn of listeners) fn(conn);
  },
});

const subscribeConnection = (fn) => {
  listeners.add(fn);
  if (last !== null) fn(last);
  return () => listeners.delete(fn);
};

const root = document.getElementById('app');
root.textContent = '';
root.classList.remove('qp-boot');
render(html`<${App} subscribeConnection=${subscribeConnection} />`, root);
