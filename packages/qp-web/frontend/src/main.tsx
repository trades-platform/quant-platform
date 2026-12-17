import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { BootShell } from '@/boot/BootShell';
import '@/styles/index.css';

const container = document.getElementById('root');
if (container === null) throw new Error('missing #root');

createRoot(container).render(
  <StrictMode>
    <BootShell />
  </StrictMode>,
);
