/// <reference types="vitest/config" />
import { fileURLToPath, URL } from 'node:url';

import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { defineConfig, type Plugin } from 'vite';

const OUT = fileURLToPath(new URL('../src/qp_web/static', import.meta.url));
const QP_WEB = `http://127.0.0.1:${process.env['QP_WEB_PORT'] ?? '8780'}`;
const DEV_ORIGINS = new Set(['http://127.0.0.1:5173', 'http://localhost:5173']);

// Dev server only: mirror qp_web.server's SPA fallback so every GET outside /static/ and /api/
// gets the app entry, exactly like production (root-level paths such as /theme-init.js are never assets).
function qpSpaAtRoot(): Plugin {
  return {
    name: 'qp-spa-at-root',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        const url = req.url ?? '/';
        if (req.method === 'GET' && !url.startsWith('/static/') && !url.startsWith('/api/')) req.url = '/static/';
        next();
      });
    },
  };
}

export default defineConfig({
  base: '/static/',
  plugins: [qpSpaAtRoot(), react(), tailwindcss()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  build: {
    outDir: OUT,
    emptyOutDir: true,
    assetsDir: 'assets',
    assetsInlineLimit: 0,
    sourcemap: false,
    manifest: false,
    cssCodeSplit: false,
    modulePreload: { polyfill: false },
    target: 'es2022',
    cssTarget: ['chrome121', 'edge121', 'firefox128', 'safari17'],
    license: { fileName: 'THIRD-PARTY-LICENSES.md' },
    reportCompressedSize: false,
    chunkSizeWarningLimit: 700,
    rolldownOptions: {
      output: {
        entryFileNames: 'assets/index-[hash].js',
        assetFileNames: 'assets/index-[hash][extname]',
      },
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: QP_WEB,
        changeOrigin: true,
        configure: (proxy) => {
          // Only this dev server's own Origin is rewritten; any other Origin passes through and qp-web rejects it.
          proxy.on('proxyReq', (req) => {
            const origin = req.getHeader('origin');
            if (typeof origin === 'string' && DEV_ORIGINS.has(origin)) req.setHeader('origin', QP_WEB);
          });
          proxy.on('proxyRes', (res) => {
            res.headers['x-accel-buffering'] = 'no';
          });
        },
      },
    },
  },
  test: { environment: 'jsdom', include: ['src/**/*.test.{ts,tsx}'], setupFiles: ['src/test/setup.ts'] },
});
