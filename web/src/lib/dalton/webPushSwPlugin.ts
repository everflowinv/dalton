import fs from 'node:fs';
import path from 'node:path';

export interface WebPushSwPlugin {
  name: string;
  writeBundle(options: { dir?: string }): void;
}

/**
 * Determine whether the current Vite build is a Dalton build that should
 * publish `/sw.js`. Uses the same criteria as `resolveIsDaltonBuild` in
 * `src/config/brand.ts`.
 */
export function shouldPublishWebPushSw(env: Record<string, string | undefined>): boolean {
  const raw = (env.VITE_DALTON_UI || '').trim().toLowerCase();
  if (raw === 'true' || raw === '1' || raw === 'yes' || raw === 'on') return true;
  if (raw === 'false' || raw === '0' || raw === 'no' || raw === 'off') return false;
  const brandMark = (env.VITE_BRAND_MARK || '').trim();
  const profile = (env.VITE_DALTON_PROFILE || '').trim().toLowerCase();
  return brandMark === 'everflow' || profile === 'core';
}

/**
 * Vite plugin that strips `sw.js` from upstream default build outputs so only
 * Dalton builds publish the Web Push service worker.
 */
export function webPushSwPlugin(env: Record<string, string | undefined>): WebPushSwPlugin | null {
  if (shouldPublishWebPushSw(env)) return null;
  return {
    name: 'dalton-exclude-web-push-sw',
    writeBundle(options) {
      if (!options.dir) return;
      const swPath = path.join(options.dir, 'sw.js');
      if (fs.existsSync(swPath)) {
        fs.unlinkSync(swPath);
      }
    },
  };
}
