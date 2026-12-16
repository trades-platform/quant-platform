import { html, useCallback, useEffect, useRef, useState } from '../lib/preact.js';
import { matchRoute } from '../lib/router.js';
import { applyDensity, applyTheme, storedDensity, storedTheme } from '../lib/theme.js';
import { ConnContext } from './context.js';
import { OperationDock } from './dock.js';
import { SideNav, SkipLink } from './nav.js';
import { StatusStrips, TopBar } from './topbar.js';
import { ReceiptList } from './writes.js';
import { OverviewPage } from '../pages/overview.js';
import { StrategiesPage, StrategyPage, WizardPage } from '../pages/strategies.js';
import { AccountPage, AccountsPage } from '../pages/accounts.js';
import { OrdersPage } from '../pages/orders.js';
import { ModulesPage } from '../pages/modules.js';
import { ControlPage, NotFoundPage } from '../pages/control.js';

function renderPage(route, onNavigate) {
  const p = route.params;
  switch (route.name) {
    case 'overview':
      return html`<${OverviewPage} onNavigate=${onNavigate} />`;
    case 'strategies':
      return html`<${StrategiesPage} onNavigate=${onNavigate} />`;
    case 'strategy-new':
      return html`<${WizardPage} key="new" />`;
    case 'strategy':
      return html`<${StrategyPage} key=${p.strategyId} strategyId=${p.strategyId} onNavigate=${onNavigate} />`;
    case 'strategy-deploy':
      return html`<${WizardPage} key=${`d:${p.strategyId}`} strategyId=${p.strategyId} />`;
    case 'accounts':
      return html`<${AccountsPage} onNavigate=${onNavigate} />`;
    case 'account':
      return html`<${AccountPage} key=${p.accountId} accountId=${p.accountId} />`;
    case 'orders':
      return html`<${OrdersPage} />`;
    case 'modules':
      return html`<${ModulesPage} />`;
    case 'control':
      return html`<${ControlPage} />`;
    default:
      return html`<${NotFoundPage} path=${p.path} onNavigate=${onNavigate} />`;
  }
}

export function App({ conn }) {
  const [route, setRoute] = useState(() => matchRoute(location.pathname));
  const [theme, setTheme] = useState(storedTheme);
  const [density, setDensity] = useState(storedDensity);
  const mainRef = useRef(null);
  const first = useRef(true);

  useEffect(() => {
    const onPop = () => setRoute(matchRoute(location.pathname));
    addEventListener('popstate', onPop);
    return () => removeEventListener('popstate', onPop);
  }, []);
  useEffect(() => {
    if (first.current) { first.current = false; return; }
    mainRef.current?.focus({ preventScroll: false });
  }, [route.name, location.pathname]);

  const onNavigate = useCallback((evt) => {
    if (evt.defaultPrevented || evt.button !== 0 || evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
    const href = evt.currentTarget.getAttribute('href');
    if (!href || !href.startsWith('/')) return;
    evt.preventDefault();
    if (href !== location.pathname) history.pushState(null, '', href);
    setRoute(matchRoute(location.pathname));
  }, []);

  return html`<${ConnContext.Provider} value=${conn}><div class="qp-shell">
    <${SkipLink} />
    <${TopBar} theme=${theme} density=${density} onTheme=${(v) => setTheme(applyTheme(v))} onDensity=${(v) => setDensity(applyDensity(v))} />
    <${StatusStrips} />
    <${SideNav} route=${route} onNavigate=${onNavigate} />
    <main id="qp-main" tabIndex="-1" ref=${mainRef} class="qp-main" data-route=${route.name}>
      <${ReceiptList} />
      ${renderPage(route, onNavigate)}
    </main>
    <${OperationDock} />
  </div></${ConnContext.Provider}>`;
}
