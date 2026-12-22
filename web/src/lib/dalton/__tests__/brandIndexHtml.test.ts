// @vitest-environment node
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  MANIFEST_FILE,
  OG_META_ENDPOINT,
  OG_TEMPLATE_CLOSE,
  OG_TEMPLATE_OPEN,
  PWA_APPLE_TOUCH_ICON_FILE,
  PWA_ICON_FILES,
  PWA_ICON_SPECS,
  PWA_THEME_COLOR_DARK,
  PWA_THEME_COLOR_LIGHT,
  brandIndexHtmlPlugin,
  buildWebManifest,
  resolveBuildPwaProfile,
  resolveIsDaltonBuildEnv,
  transformBrandIndexHtml,
} from '../brandIndexHtml';
import { daltonPwaAssetsPlugin } from '../../../../scripts/vite-plugins/daltonPwa';

const WEB_ROOT = resolve(__dirname, '../../../..');
const REAL_INDEX_HTML = readFileSync(resolve(WEB_ROOT, 'index.html'), 'utf8');

function pngSize(bytes: Buffer): { width: number; height: number } {
  expect(bytes.subarray(0, 8).toString('hex')).toBe('89504e470d0a1a0a');
  return { width: bytes.readUInt32BE(16), height: bytes.readUInt32BE(20) };
}

function collectEmittedAssets(env: Record<string, string | undefined>): Map<string, string | Uint8Array> {
  const plugin = daltonPwaAssetsPlugin(env, WEB_ROOT);
  expect(plugin).not.toBeNull();
  const emitted = new Map<string, string | Uint8Array>();
  const ctx = {
    emitFile(file: { type: string; fileName: string; source: string | Uint8Array }) {
      emitted.set(file.fileName, file.source);
    },
  };
  const generateBundle = plugin!.generateBundle;
  if (typeof generateBundle === 'function') {
    generateBundle.call(ctx as never, {} as never, {} as never, false);
  }
  return emitted;
}

function stripHtmlComments(html: string): string {
  return html.replace(/<!--[\s\S]*?-->/g, '');
}

/**
 * Minimal faithful simulator of Caddy's `templates { between <!--@ @--> }`
 * for the `if false ... else ... httpInclude ... end` block emitted by brandIndexHtml.
 */
function simulateCaddyShareRender(html: string, backendFragment: string): string {
  const pattern = new RegExp(
    `${OG_TEMPLATE_OPEN}\\s*if false\\s*${OG_TEMPLATE_CLOSE}` +
      `[\\s\\S]*?` +
      `${OG_TEMPLATE_OPEN}\\s*else\\s*${OG_TEMPLATE_CLOSE}` +
      `${OG_TEMPLATE_OPEN}\\s*httpInclude \\(printf "${OG_META_ENDPOINT}\\?path=%s" \\(urlquery \\.OriginalReq\\.URL\\.Path\\)\\)\\s*${OG_TEMPLATE_CLOSE}` +
      `${OG_TEMPLATE_OPEN}\\s*end\\s*${OG_TEMPLATE_CLOSE}`,
  );
  expect(html).toMatch(pattern);
  return html.replace(pattern, backendFragment);
}

describe('brandIndexHtml', () => {
  it('source index.html contains no accidental template delimiters', () => {
    expect(REAL_INDEX_HTML).not.toContain(OG_TEMPLATE_OPEN);
    expect(REAL_INDEX_HTML).not.toContain(OG_TEMPLATE_CLOSE);
  });

  it('wraps OG tags in a Caddy template placeholder that falls back to brand on static routes', () => {
    const plugin = brandIndexHtmlPlugin({
      VITE_BRAND_NAME: 'Everflow',
      VITE_BRAND_MARK: 'everflow',
    });
    expect(plugin).not.toBeNull();
    expect(plugin?.name).toBe('dalton-brand-index-html');

    const built = plugin!.transformIndexHtml(REAL_INDEX_HTML);
    expect(built).toContain('<title>Everflow</title>');
    expect(built).toContain('href="/everflow/favicon.svg"');
    expect(built).toContain('<meta name="application-name" content="Everflow" />');

    // Non-share route (served statically without Caddy templates): HTML comments
    // are ignored and exactly one static brand og:title / og:site_name remains.
    const staticParsed = stripHtmlComments(built);
    const ogTitles = staticParsed.match(/<meta\s+property="og:title"[^>]*>/g) ?? [];
    const ogSites = staticParsed.match(/<meta\s+property="og:site_name"[^>]*>/g) ?? [];
    expect(ogTitles).toEqual(['<meta property="og:title" content="Everflow" />']);
    expect(ogSites).toEqual(['<meta property="og:site_name" content="Everflow" />']);
    expect(staticParsed).not.toContain('httpInclude');
  });

  it('produces exactly one og:title on share routes after Caddy template rendering', () => {
    const built = transformBrandIndexHtml(REAL_INDEX_HTML, {
      VITE_BRAND_NAME: 'Everflow',
      VITE_BRAND_MARK: 'everflow',
    });
    const fragment = [
      '<meta property="og:site_name" content="Everflow" />',
      '<meta property="og:title" content="英伟达 Q3 财报深度分析" />',
      '<meta property="og:description" content="来自 Everflow 的分享" />',
    ].join('\n');

    const rendered = simulateCaddyShareRender(built, fragment);
    const ogTitles = rendered.match(/<meta\s+property="og:title"[^>]*>/g) ?? [];
    const ogSites = rendered.match(/<meta\s+property="og:site_name"[^>]*>/g) ?? [];
    const ogDescs = rendered.match(/<meta\s+property="og:description"[^>]*>/g) ?? [];

    expect(ogTitles).toEqual(['<meta property="og:title" content="英伟达 Q3 财报深度分析" />']);
    expect(ogSites).toEqual(['<meta property="og:site_name" content="Everflow" />']);
    expect(ogDescs).toEqual(['<meta property="og:description" content="来自 Everflow 的分享" />']);
    expect(rendered).not.toContain(OG_TEMPLATE_OPEN);
    expect(rendered).not.toContain(OG_TEMPLATE_CLOSE);
  });

  it('defaults to Dalton on core profile builds without hardcoding Everflow', () => {
    const built = transformBrandIndexHtml(REAL_INDEX_HTML, {
      VITE_DALTON_PROFILE: 'core',
    });
    const staticParsed = stripHtmlComments(built);
    expect(built).toContain('<title>Dalton</title>');
    expect(built).toContain('href="/logo-favicon.svg"');
    expect(staticParsed).toContain('<meta property="og:site_name" content="Dalton" />');
    expect(staticParsed).toContain('<meta property="og:title" content="Dalton" />');
    const headSection = built.slice(0, built.indexOf('</head>'));
    expect(headSection).not.toContain('Everflow');
  });

  it('returns null and leaves HTML untouched for upstream builds with no brand env', () => {
    expect(brandIndexHtmlPlugin({})).toBeNull();
    expect(daltonPwaAssetsPlugin({}, WEB_ROOT)).toBeNull();
    expect(resolveIsDaltonBuildEnv({})).toBe(false);
    expect(resolveBuildPwaProfile({})).toBeNull();
    const built = transformBrandIndexHtml(REAL_INDEX_HTML, {});
    expect(built).toBe(REAL_INDEX_HTML);
    expect(built).not.toContain('manifest.webmanifest');
    expect(built).not.toContain('apple-touch-icon');
    expect(built).not.toContain('apple-mobile-web-app-capable');
  });

  it('does not emit manifest, icons, or standalone tags on upstream default VITE_BRAND_NAME=LangAlpha builds', () => {
    const upstreamEnv = { VITE_BRAND_NAME: 'LangAlpha' };
    expect(resolveIsDaltonBuildEnv(upstreamEnv)).toBe(false);
    expect(resolveBuildPwaProfile(upstreamEnv)).toBeNull();
    expect(daltonPwaAssetsPlugin(upstreamEnv, WEB_ROOT)).toBeNull();

    const built = transformBrandIndexHtml(REAL_INDEX_HTML, upstreamEnv);
    expect(built).not.toContain('manifest.webmanifest');
    expect(built).not.toContain('apple-touch-icon');
    expect(built).not.toContain('apple-mobile-web-app-capable');
    expect(built).not.toContain('mobile-web-app-capable');
    expect(built).not.toContain('theme-color');

    const forcedOff = { VITE_BRAND_NAME: 'Everflow', VITE_BRAND_MARK: 'everflow', VITE_DALTON_UI: 'false' };
    expect(resolveIsDaltonBuildEnv(forcedOff)).toBe(false);
    expect(resolveBuildPwaProfile(forcedOff)).toBeNull();
    expect(daltonPwaAssetsPlugin(forcedOff, WEB_ROOT)).toBeNull();
  });

  it('HTML-escapes special characters in brand name', () => {
    const built = transformBrandIndexHtml(REAL_INDEX_HTML, {
      VITE_BRAND_NAME: 'A & "B" <C>',
      VITE_DALTON_PROFILE: 'core',
    });
    expect(built).toContain('<title>A &amp; &quot;B&quot; &lt;C&gt;</title>');
    expect(built).toContain('content="A &amp; &quot;B&quot; &lt;C&gt;"');
    expect(built).toContain('<meta name="apple-mobile-web-app-title" content="A &amp; &quot;B&quot; &lt;C&gt;" />');
  });

  it('emits Everflow PWA manifest, tags, and deduplicated resized PNG icons', () => {
    const env = { VITE_BRAND_NAME: 'Everflow', VITE_BRAND_MARK: 'everflow' };
    expect(resolveIsDaltonBuildEnv(env)).toBe(true);
    expect(resolveBuildPwaProfile(env)).toBe('everflow');
    const built = transformBrandIndexHtml(REAL_INDEX_HTML, env);
    expect(built).toContain(`<link rel="manifest" href="/${MANIFEST_FILE}" />`);
    expect(built).toContain(`<link rel="apple-touch-icon" sizes="180x180" href="/${PWA_APPLE_TOUCH_ICON_FILE}" />`);
    expect(built).toContain('<meta name="mobile-web-app-capable" content="yes" />');
    expect(built).toContain('<meta name="apple-mobile-web-app-capable" content="yes" />');
    expect(built).toContain('<meta name="apple-mobile-web-app-status-bar-style" content="default" />');
    expect(built).toContain('<meta name="apple-mobile-web-app-title" content="Everflow" />');
    expect(built).toContain(`<meta name="theme-color" media="(prefers-color-scheme: light)" content="${PWA_THEME_COLOR_LIGHT}" />`);
    expect(built).toContain(`<meta name="theme-color" media="(prefers-color-scheme: dark)" content="${PWA_THEME_COLOR_DARK}" />`);

    const emitted = collectEmittedAssets(env);
    expect([...emitted.keys()].sort()).toEqual([MANIFEST_FILE, ...PWA_ICON_FILES].sort());
    expect(emitted.has('icon-maskable-512.png')).toBe(false);
    const manifest = JSON.parse(String(emitted.get(MANIFEST_FILE)));
    expect(manifest).toEqual(buildWebManifest('Everflow'));
    expect(manifest.display).toBe('standalone');
    expect(manifest.start_url).toBe('/');
    expect(manifest.scope).toBe('/');
    expect(manifest.icons).toEqual([
      { src: '/icon-192.png', sizes: '192x192', type: 'image/png', purpose: 'any' },
      { src: '/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'any' },
      { src: '/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
    ]);
    expect(PWA_ICON_FILES).toEqual([PWA_APPLE_TOUCH_ICON_FILE, ...PWA_ICON_SPECS.map((s) => s.file)]);
    expect(pngSize(Buffer.from(emitted.get('apple-touch-icon.png') as Uint8Array))).toEqual({ width: 180, height: 180 });
    expect(pngSize(Buffer.from(emitted.get('icon-192.png') as Uint8Array))).toEqual({ width: 192, height: 192 });
    expect(pngSize(Buffer.from(emitted.get('icon-512.png') as Uint8Array))).toEqual({ width: 512, height: 512 });
  });

  it('emits Core PWA manifest, tags, and Core-specific PNG icons', () => {
    const coreEnv = { VITE_DALTON_PROFILE: 'core' };
    const everflowEnv = { VITE_BRAND_NAME: 'Everflow', VITE_BRAND_MARK: 'everflow' };
    expect(resolveIsDaltonBuildEnv(coreEnv)).toBe(true);
    expect(resolveBuildPwaProfile(coreEnv)).toBe('core');

    const built = transformBrandIndexHtml(REAL_INDEX_HTML, coreEnv);
    expect(built).toContain(`<link rel="manifest" href="/${MANIFEST_FILE}" />`);
    expect(built).toContain(`<link rel="apple-touch-icon" sizes="180x180" href="/${PWA_APPLE_TOUCH_ICON_FILE}" />`);
    expect(built).toContain('<meta name="apple-mobile-web-app-title" content="Dalton" />');

    const coreEmitted = collectEmittedAssets(coreEnv);
    const everflowEmitted = collectEmittedAssets(everflowEnv);
    const coreManifest = JSON.parse(String(coreEmitted.get(MANIFEST_FILE)));
    expect(coreManifest.name).toBe('Dalton');
    expect(coreManifest.short_name).toBe('Dalton');
    expect(coreManifest.display).toBe('standalone');
    expect(coreEmitted.has('icon-maskable-512.png')).toBe(false);
    expect(Buffer.from(coreEmitted.get('icon-192.png') as Uint8Array)).not.toEqual(
      Buffer.from(everflowEmitted.get('icon-192.png') as Uint8Array),
    );
    expect(pngSize(Buffer.from(coreEmitted.get('apple-touch-icon.png') as Uint8Array))).toEqual({ width: 180, height: 180 });
    expect(pngSize(Buffer.from(coreEmitted.get('icon-192.png') as Uint8Array))).toEqual({ width: 192, height: 192 });
    expect(pngSize(Buffer.from(coreEmitted.get('icon-512.png') as Uint8Array))).toEqual({ width: 512, height: 512 });

    const customDaltonEnv = { VITE_BRAND_NAME: 'Custom Core', VITE_DALTON_UI: 'true' };
    expect(resolveBuildPwaProfile(customDaltonEnv)).toBe('core');
    expect(JSON.parse(String(collectEmittedAssets(customDaltonEnv).get(MANIFEST_FILE))).name).toBe('Custom Core');
  });
});
