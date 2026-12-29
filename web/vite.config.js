import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { defineConfig, loadEnv } from 'vite';

const rootDir = fileURLToPath(new URL('.', import.meta.url));
// One level up from `web/` is the repository root. Resolving it via dirname()
// first landed a level too high, so loadEnv read a directory outside the repo
// and the dev proxy silently ran without API_KEY.
const repoRoot = resolve(rootDir, '..');

// The dashboard also answers /reports and /reports/<id>: on the VM nginx hands them index.html. The side menu links
// there from Team and Settings (a full page load), so the dev and preview servers do the same instead of a 404.
function serveDashboardForReports(req, _res, next) {
  const [path, query] = req.url.split('?');
  if (path === '/reports' || path.startsWith('/reports/')) req.url = `/index.html${query ? `?${query}` : ''}`;
  next();
}
const reportsFallback = {
  name: 'reports-to-dashboard',
  configureServer: (server) => { server.middlewares.use(serveDashboardForReports); },
  configurePreviewServer: (server) => { server.middlewares.use(serveDashboardForReports); },
};

export default defineConfig(({ mode }) => {
  const rootEnv = loadEnv(mode, repoRoot, '');
  const apiKey = process.env.API_KEY || rootEnv.API_KEY || '';
  const apiTarget = process.env.VITE_DEV_API_TARGET || 'http://127.0.0.1:8000';
  const apiProxy = {
    target: apiTarget,
    changeOrigin: true,
    configure(proxy) {
      proxy.on('proxyReq', (proxyReq) => {
        if (apiKey) proxyReq.setHeader('X-API-Key', apiKey);
      });
    },
  };

  return {
    appType: 'mpa',
    plugins: [reportsFallback],
    build: {
      rollupOptions: {
        input: {
          main: resolve(rootDir, 'index.html'),
          landing: resolve(rootDir, 'landing.html'),
          login: resolve(rootDir, 'login.html'),
          register: resolve(rootDir, 'register.html'),
          forgot: resolve(rootDir, 'forgot-password.html'),
          reset: resolve(rootDir, 'reset-password.html'),
          verify: resolve(rootDir, 'verify-email.html'),
          admin: resolve(rootDir, 'admin.html'),
          onboarding: resolve(rootDir, 'onboarding.html'),
          settings: resolve(rootDir, 'settings.html'),
        },
      },
    },
    server: {
      port: 5173,
      proxy: {
        '/api': {
          ...apiProxy,
          rewrite: (path) => path.replace(/^\/api\/?/, '/'),
        },
        '/auth': apiProxy,
        '/dashboard': apiProxy,
        // A regex key: the plain prefix '/onboarding' also caught the page /onboarding.html and sent it to the API (404).
        '^/onboarding/': apiProxy,
      },
    },
  };
});
