/**
 * Playwright config for the responsiveness measurements in this folder only.
 * Run from web/: pnpm exec playwright test -c perf/playwright.config.ts
 * Flags are documented in perf/README.md.
 */
import { fileURLToPath } from 'node:url';
import { defineConfig } from '@playwright/test';

const WEB_DIR = fileURLToPath(new URL('..', import.meta.url));
const APP_PORT = Number(process.env.PERF_APP_PORT || 5189);
// The API origin baked into the app. The spec starts its streaming mock here
// and route-intercepts everything else on it, so the port must be free.
const API_PORT = Number(process.env.PERF_API_PORT || 4290);
process.env.PERF_API_PORT = String(API_PORT);
const BUILD = !!process.env.PERF_BUILD;
// Dalton UI on by default, as production ships; PERF_DALTON=0 measures upstream UI.
const DALTON = process.env.PERF_DALTON !== '0';
const OUT_DIR = `dist-perf/measure-${DALTON ? 'dalton' : 'oss'}`;

const command = BUILD
  ? `pnpm exec vite build --outDir ${OUT_DIR} --logLevel error${process.env.PERF_UNMINIFIED ? ' --minify false' : ''}`
    + ` && pnpm exec vite preview --host 127.0.0.1 --strictPort --port ${APP_PORT} --outDir ${OUT_DIR}`
  : `pnpm exec vite --host 127.0.0.1 --strictPort --port ${APP_PORT}`;

export default defineConfig({
  testDir: '.',
  testMatch: /measure\.spec\.ts$/,
  outputDir: `${WEB_DIR}/test-results/perf-measure`,
  timeout: 360_000,
  // DALTON-HOOK(perf-streaming): cap total perf run duration so a stalled dev server or browser never hangs indefinitely
  globalTimeout: 900_000,
  retries: 0,
  fullyParallel: false,
  // One browser alone on the CPUs: a second would move the frame timings.
  workers: 1,
  reporter: 'list',
  use: {
    baseURL: `http://127.0.0.1:${APP_PORT}`,
    browserName: 'chromium',
    trace: 'off',
  },
  webServer: {
    command,
    cwd: WEB_DIR,
    port: APP_PORT,
    timeout: BUILD ? 600_000 : 120_000,
    // Always our own server: the env below (oss auth, mock API origin) is load-bearing.
    reuseExistingServer: false,
    env: {
      VITE_HOST_MODE: 'oss',
      VITE_DALTON_AUTH: '',
      VITE_SUPABASE_URL: '',
      VITE_SUPABASE_PUBLISHABLE_KEY: '',
      VITE_SENTRY_DSN: '',
      VITE_API_BASE_URL: `http://127.0.0.1:${API_PORT}`,
      ...(DALTON ? { VITE_DALTON_UI: 'true' } : {}),
    },
  },
});
