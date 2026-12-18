// Static route table: every page is statically imported into the single entry (no lazy routes), so a hot-upgraded
// qp-web never 404s a chunk an old tab asks for.

import { Route, Routes, useLocation } from 'react-router';

import { UiShowcase } from '@/dev/UiShowcase';
import { StatesShowcase } from '@/dev/StatesShowcase';
import { AccountDetailPage } from '@/features/accounts/AccountDetailPage';
import { AccountsPage } from '@/features/accounts/AccountsPage';
import { ControlPage } from '@/features/control/ControlPage';
import { DataModulePage } from '@/features/modules/DataModulePage';
import { DataSourcePage } from '@/features/modules/DataSourcePage';
import { ModulesPage } from '@/features/modules/ModulesPage';
import { OrdersPage } from '@/features/orders/OrdersPage';
import { OverviewPage } from '@/features/overview/OverviewPage';
import { SettingsPage } from '@/features/settings/SettingsPage';
import { StrategiesPage } from '@/features/strategies/StrategiesPage';
import { StrategyDetailPage } from '@/features/strategy-detail/StrategyDetailPage';
import { StrategyWizardPage } from '@/features/strategy-wizard/StrategyWizardPage';
import { matchRoute, type RouteName } from '@/lib/domain';

import { NotFoundPage } from './NotFoundPage';

/** The 9 route groups (13 paths). `/strategies/@<id>` is the unambiguous alias of `/strategies/<id>`. */
export const ROUTE_TABLE: readonly { readonly path: string; readonly name: RouteName }[] = [
  { path: '/', name: 'overview' },
  { path: '/strategies', name: 'strategies' },
  { path: '/strategies/new', name: 'strategy-new' },
  { path: '/strategies/:sid', name: 'strategy' },
  { path: '/strategies/:sid/deploy', name: 'strategy-deploy' },
  { path: '/accounts', name: 'accounts' },
  { path: '/accounts/:aid', name: 'account' },
  { path: '/orders', name: 'orders' },
  { path: '/modules', name: 'modules' },
  { path: '/modules/data', name: 'modules-data' },
  { path: '/modules/data/sources/:sid', name: 'modules-data-source' },
  { path: '/control', name: 'control' },
  { path: '/settings', name: 'settings' },
];

/** Parameterised routes re-validate with the shared matcher (id grammar, `@` alias) and fall back to 404. */
function MatchedPage() {
  const { pathname } = useLocation();
  const m = matchRoute(pathname);
  switch (m.name) {
    case 'strategy':
      return <StrategyDetailPage key={m.params.strategyId} strategyId={m.params.strategyId} />;
    case 'strategy-deploy':
      return <StrategyWizardPage key={m.params.strategyId} mode="deploy" strategyId={m.params.strategyId} />;
    case 'account':
      return <AccountDetailPage key={m.params.accountId} accountId={m.params.accountId} />;
    case 'modules-data-source':
      return <DataSourcePage key={m.params.sourceId} sourceId={m.params.sourceId} />;
    default:
      return <NotFoundPage path={pathname} />;
  }
}

function NotFoundRoute() {
  const { pathname } = useLocation();
  return <NotFoundPage path={pathname} />;
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<OverviewPage />} />
      <Route path="/strategies" element={<StrategiesPage />} />
      <Route path="/strategies/new" element={<StrategyWizardPage mode="new" />} />
      <Route path="/strategies/:sid" element={<MatchedPage />} />
      <Route path="/strategies/:sid/deploy" element={<MatchedPage />} />
      <Route path="/accounts" element={<AccountsPage />} />
      <Route path="/accounts/:aid" element={<MatchedPage />} />
      <Route path="/orders" element={<OrdersPage />} />
      <Route path="/modules" element={<ModulesPage />} />
      <Route path="/modules/data" element={<DataModulePage />} />
      <Route path="/modules/data/sources/:sid" element={<MatchedPage />} />
      <Route path="/control" element={<ControlPage />} />
      <Route path="/settings" element={<SettingsPage />} />
      {import.meta.env.DEV ? <Route path="/__dev/ui" element={<UiShowcase />} /> : null}
      {import.meta.env.DEV ? <Route path="/__dev/states" element={<StatesShowcase />} /> : null}
      <Route path="*" element={<NotFoundRoute />} />
    </Routes>
  );
}
