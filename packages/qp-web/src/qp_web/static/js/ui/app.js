import { html, useCallback, useEffect, useState } from '../lib/preact.js';
import { matchRoute } from '../lib/router.js';
import { applyDensity, applyTheme, storedDensity, storedTheme } from '../lib/theme.js';
import { SideNav } from './nav.js';
import { StatusStrips, TopBar } from './topbar.js';
import { OverviewPage } from '../pages/overview.js';
import { StrategiesPage, StrategyPage, WizardPage } from '../pages/strategies.js';
import { AccountPage, AccountsPage, ControlPage, ModulesPage, NotFoundPage, OrdersPage } from '../pages/others.js';

const INITIAL_CONN = Object.freeze({ meta: null, transport: 'no_stream', l2AgeMs: null, writesLocked: false });

function renderPage(route, conn, onNavigate) {
  const p = route.params;
  switch (route.name) {
    case 'overview':
      return html`<${OverviewPage} conn=${conn} />`;
    case 'strategies':
      return html`<${StrategiesPage} onNavigate=${onNavigate} />`;
    case 'strategy-new':
      return html`<${WizardPage} />`;
    case 'strategy':
      return html`<${StrategyPage} strategyId=${p.strategyId} />`;
    case 'strategy-deploy':
      return html`<${WizardPage} strategyId=${p.strategyId} />`;
    case 'accounts':
      return html`<${AccountsPage} />`;
    case 'account':
      return html`<${AccountPage} accountId=${p.accountId} />`;
    case 'orders':
      return html`<${OrdersPage} />`;
    case 'modules':
      return html`<${ModulesPage} />`;
    case 'control':
      return html`<${ControlPage} />`;
    default:
      return html`<${NotFoundPage} path=${p.path} />`;
  }
}

export function App({ subscribeConnection }) {
  const [route, setRoute] = useState(() => matchRoute(location.pathname));
  const [conn, setConn] = useState(INITIAL_CONN);
  const [theme, setTheme] = useState(storedTheme);
  const [density, setDensity] = useState(storedDensity);

  useEffect(() => subscribeConnection(setConn), [subscribeConnection]);
  useEffect(() => {
    const onPop = () => setRoute(matchRoute(location.pathname));
    addEventListener('popstate', onPop);
    return () => removeEventListener('popstate', onPop);
  }, []);

  const onNavigate = useCallback((evt) => {
    if (evt.defaultPrevented || evt.button !== 0 || evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
    const href = evt.currentTarget.getAttribute('href');
    if (!href || !href.startsWith('/')) return;
    evt.preventDefault();
    if (href !== location.pathname) history.pushState(null, '', href);
    setRoute(matchRoute(location.pathname));
  }, []);

  return html`<div class="qp-shell">
    <${TopBar}
      conn=${conn}
      theme=${theme}
      density=${density}
      onTheme=${(v) => setTheme(applyTheme(v))}
      onDensity=${(v) => setDensity(applyDensity(v))}
    />
    <${StatusStrips} conn=${conn} />
    <${SideNav} route=${route} onNavigate=${onNavigate} />
    <main class="qp-main" data-route=${route.name}>${renderPage(route, conn, onNavigate)}</main>
  </div>`;
}
