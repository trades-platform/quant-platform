import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router';

import { AppShell } from '@/app/AppShell';
import { AppRoutes } from '@/app/router';
import { RealtimeProvider } from '@/hooks/useRealtime';
import { RealtimeEngine } from '@/lib/realtime';
import '@/styles/index.css';

const engine = new RealtimeEngine();

const container = document.getElementById('root');
if (container === null) throw new Error('missing #root');

createRoot(container).render(
  <StrictMode>
    <RealtimeProvider engine={engine}>
      <BrowserRouter>
        <AppShell>
          <AppRoutes />
        </AppShell>
      </BrowserRouter>
    </RealtimeProvider>
  </StrictMode>,
);
