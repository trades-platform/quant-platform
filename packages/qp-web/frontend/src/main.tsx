import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter, Link, Route, Routes } from 'react-router';

import { AppShell } from '@/app/AppShell';
import { OverviewPage } from '@/features/overview/OverviewPage';
import { RealtimeProvider } from '@/hooks/useRealtime';
import { RealtimeEngine } from '@/lib/realtime';
import '@/styles/index.css';

const engine = new RealtimeEngine();

function PlaceholderRoute({ title, path }: { title: string; path: string }) {
  return (
    <section>
      <div className="qp-masthead">
        <div>
          <p className="qp-eyebrow">控制台路由 · 首期高保真样板阶段</p>
          <h1 className="qp-page-title" tabIndex={-1}>
            {title}
          </h1>
          <p className="qp-masthead-sub">
            当前路由 <code className="font-mono">{path}</code> 待首页视觉定型确认后展开实现。
          </p>
        </div>
        <div className="qp-masthead-actions">
          <Link to="/" className="qp-btn" data-variant="primary">
            返回运行总览
          </Link>
        </div>
      </div>
    </section>
  );
}

const container = document.getElementById('root');
if (container === null) throw new Error('missing #root');

createRoot(container).render(
  <StrictMode>
    <RealtimeProvider engine={engine}>
      <BrowserRouter>
        <AppShell>
          <Routes>
            <Route path="/" element={<OverviewPage />} />
            <Route path="/strategies" element={<PlaceholderRoute title="策略列表" path="/strategies" />} />
            <Route path="/strategies/new" element={<PlaceholderRoute title="新建策略向导" path="/strategies/new" />} />
            <Route path="/strategies/:strategyId" element={<PlaceholderRoute title="策略详情" path="/strategies/:id" />} />
            <Route path="/strategies/:strategyId/deploy" element={<PlaceholderRoute title="登记新代次" path="/strategies/:id/deploy" />} />
            <Route path="/orders" element={<PlaceholderRoute title="订单与队列" path="/orders" />} />
            <Route path="/accounts" element={<PlaceholderRoute title="账户与交易门" path="/accounts" />} />
            <Route path="/accounts/:accountId" element={<PlaceholderRoute title="账户详情" path="/accounts/:id" />} />
            <Route path="/modules" element={<PlaceholderRoute title="内部模块" path="/modules" />} />
            <Route path="/control" element={<PlaceholderRoute title="运维控制" path="/control" />} />
            <Route path="*" element={<PlaceholderRoute title="未找到页面" path="/*" />} />
          </Routes>
        </AppShell>
      </BrowserRouter>
    </RealtimeProvider>
  </StrictMode>,
);
