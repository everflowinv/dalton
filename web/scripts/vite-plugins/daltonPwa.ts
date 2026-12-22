// Emits manifest.webmanifest and pre-resized PNG icons for Dalton builds (everflow / core).
// Kept separate from brandIndexHtml.ts so that module stays DOM-clean for tsconfig.app.json.
import fs from 'node:fs';
import path from 'node:path';
import type { Plugin } from 'vite';
import {
  MANIFEST_FILE,
  PWA_ICON_FILES,
  buildWebManifest,
  resolveBuildBrandName,
  resolveBuildPwaProfile,
} from '../../src/lib/dalton/brandIndexHtml.ts';

const ICON_FILE_SET = new Set<string>(PWA_ICON_FILES);

/**
 * Vite plugin that emits `manifest.webmanifest` and the active profile's
 * committed PNG icons for standalone home-screen web apps.
 * Returns `null` on upstream default builds (no brand env set).
 */
export function daltonPwaAssetsPlugin(
  env: Record<string, string | undefined>,
  root: string,
): Plugin | null {
  const name = resolveBuildBrandName(env);
  const profile = resolveBuildPwaProfile(env);
  if (!name || !profile) return null;

  const assetDir = path.resolve(root, 'src/lib/dalton/pwaAssets', profile);
  const missing = PWA_ICON_FILES.filter((file) => !fs.existsSync(path.join(assetDir, file)));
  if (missing.length) {
    throw new Error(`[dalton-pwa] ${assetDir} lacks ${missing.join(', ')}`);
  }
  const manifestSource = `${JSON.stringify(buildWebManifest(name), null, 2)}\n`;

  return {
    name: 'dalton-pwa-assets',
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: MANIFEST_FILE,
        source: manifestSource,
      });
      for (const file of PWA_ICON_FILES) {
        this.emitFile({
          type: 'asset',
          fileName: file,
          source: fs.readFileSync(path.join(assetDir, file)),
        });
      }
    },
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const file = req.url?.split('?')[0].slice(1);
        if (!file) return next();
        if (file === MANIFEST_FILE) {
          res.setHeader('Content-Type', 'application/manifest+json; charset=utf-8');
          res.setHeader('Cache-Control', 'no-cache, no-store, must-revalidate');
          res.end(manifestSource);
          return;
        }
        if (ICON_FILE_SET.has(file)) {
          res.setHeader('Content-Type', 'image/png');
          res.end(fs.readFileSync(path.join(assetDir, file)));
          return;
        }
        return next();
      });
    },
  };
}
