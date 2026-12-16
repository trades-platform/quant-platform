import { html, render } from './lib/preact.js';
import { ViewStore } from './lib/store.js';
import { applyDensity, applyTheme, storedDensity, storedTheme, syncAcrossTabs } from './lib/theme.js';
import { createConnection } from './connection.js';
import { App } from './ui/app.js';

// index.html pins the default light theme on <html> statically, so the first
// paint is light even before this module runs; here we only apply the stored preference.
applyTheme(storedTheme(), { persist: false });
applyDensity(storedDensity(), { persist: false });
syncAcrossTabs();

const conn = createConnection({ store: new ViewStore() });
conn.start();

const root = document.getElementById('app');
root.textContent = '';
root.classList.remove('qp-boot');
render(html`<${App} conn=${conn} />`, root);
