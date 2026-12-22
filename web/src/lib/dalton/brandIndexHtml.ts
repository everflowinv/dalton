/**
 * Build-time HTML branding + Caddy OpenGraph template placeholder.
 *
 * Non-share routes serve the static `index.html` verbatim: the `<!--@ ... @-->`
 * directives stay harmless HTML comments, leaving the static brand `og:site_name`
 * and `og:title` active.
 *
 * Public share routes (`/s/<token>`, `/a/<token>`) run Caddy `templates` with
 * `between <!--@ @-->`: the `if false` branch drops the static OG tags and
 * `httpInclude` splices the backend `/api/v1/public/og-meta` fragment so only a
 * single `og:title` appears in `<head>`. If the backend is unavailable, Caddy's
 * `handle_errors` serves static `index.html` with status 200 as the brand fallback.
 */

export const OG_META_ENDPOINT = '/api/v1/public/og-meta';
export const OG_TEMPLATE_OPEN = '<!--@';
export const OG_TEMPLATE_CLOSE = '@-->';
export const MANIFEST_FILE = 'manifest.webmanifest';
export const PWA_THEME_COLOR_LIGHT = '#FFFFFF';
export const PWA_THEME_COLOR_DARK = '#191919';
export const PWA_APPLE_TOUCH_ICON_FILE = 'apple-touch-icon.png';

/** Single source of truth for emitted manifest icons and their purposes. */
export const PWA_ICON_SPECS = [
  { file: 'icon-192.png', sizes: '192x192', type: 'image/png', purposes: ['any'] },
  { file: 'icon-512.png', sizes: '512x512', type: 'image/png', purposes: ['any', 'maskable'] },
] as const;

export const PWA_ICON_FILES = [
  PWA_APPLE_TOUCH_ICON_FILE,
  ...PWA_ICON_SPECS.map((spec) => spec.file),
] as const;

export type BuildPwaProfile = 'everflow' | 'core';

export interface WebManifestIcon {
  src: string;
  sizes: string;
  type: 'image/png';
  purpose: 'any' | 'maskable';
}

export interface WebManifest {
  name: string;
  short_name: string;
  start_url: '/';
  scope: '/';
  display: 'standalone';
  background_color: string;
  theme_color: string;
  icons: WebManifestIcon[];
}

export interface BrandIndexHtmlPlugin {
  name: string;
  transformIndexHtml(html: string): string;
}

function escapeHtmlAttr(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/**
 * Resolve the static HTML brand name from Vite build env vars.
 * Returns `''` when neither `VITE_BRAND_NAME` nor `VITE_DALTON_PROFILE=core` is set
 * (leaving upstream builds unmodified).
 */
export function resolveBuildBrandName(env: Record<string, string | undefined>): string {
  const explicit = (env.VITE_BRAND_NAME || '').trim();
  if (explicit) return explicit;
  const profile = (env.VITE_DALTON_PROFILE || '').trim().toLowerCase();
  if (profile === 'core') return 'Dalton';
  if (profile === 'everflow') return 'Everflow';
  return '';
}

/**
 * Build-time Dalton flag mirroring `config/brand.ts#isDaltonBuild`, without
 * defaulting an unset `VITE_DALTON_PROFILE` to `'everflow'` (upstream builds
 * name their own brand with no Dalton env vars).
 */
export function resolveIsDaltonBuildEnv(env: Record<string, string | undefined>): boolean {
  const raw = (env.VITE_DALTON_UI || '').trim().toLowerCase();
  if (raw === 'true' || raw === '1' || raw === 'yes' || raw === 'on') return true;
  if (raw === 'false' || raw === '0' || raw === 'no' || raw === 'off') return false;
  const mark = (env.VITE_BRAND_MARK || '').trim().toLowerCase();
  const profile = (env.VITE_DALTON_PROFILE || '').trim().toLowerCase();
  return mark === 'everflow' || profile === 'core' || profile === 'everflow';
}

/**
 * Resolve which committed PWA icon set (`everflow` or `core`) to emit.
 * Returns `null` on upstream default builds (a brand name
 * with no Dalton flags) so no manifest, icons, or standalone tags are added.
 */
export function resolveBuildPwaProfile(
  env: Record<string, string | undefined>,
): BuildPwaProfile | null {
  if (!resolveIsDaltonBuildEnv(env)) return null;
  const mark = (env.VITE_BRAND_MARK || '').trim().toLowerCase();
  const profile = (env.VITE_DALTON_PROFILE || '').trim().toLowerCase();
  return mark === 'everflow' || profile === 'everflow' ? 'everflow' : 'core';
}

/**
 * Build the static web app manifest JSON payload for standalone home-screen launch.
 */
export function buildWebManifest(name: string): WebManifest {
  return {
    name,
    short_name: name,
    start_url: '/',
    scope: '/',
    display: 'standalone',
    background_color: PWA_THEME_COLOR_DARK,
    theme_color: PWA_THEME_COLOR_DARK,
    icons: PWA_ICON_SPECS.flatMap(({ file, sizes, type, purposes }) =>
      purposes.map((purpose) => ({
        src: `/${file}`,
        sizes,
        type,
        purpose,
      })),
    ),
  };
}

/**
 * Build the Caddy-template-replaceable OpenGraph meta block for `<head>`.
 */
export function buildOgPlaceholderBlock(brandName: string): string {
  const safeBrand = escapeHtmlAttr(brandName);
  const staticOg = [
    `<meta property="og:site_name" content="${safeBrand}" />`,
    `    <meta property="og:title" content="${safeBrand}" />`,
  ].join('\n');
  const includeExpr = `httpInclude (printf "${OG_META_ENDPOINT}?path=%s" (urlquery .OriginalReq.URL.Path))`;
  return (
    `${OG_TEMPLATE_OPEN} if false ${OG_TEMPLATE_CLOSE}` +
    `${staticOg}` +
    `${OG_TEMPLATE_OPEN} else ${OG_TEMPLATE_CLOSE}` +
    `${OG_TEMPLATE_OPEN} ${includeExpr} ${OG_TEMPLATE_CLOSE}` +
    `${OG_TEMPLATE_OPEN} end ${OG_TEMPLATE_CLOSE}`
  );
}

/**
 * Transform `index.html` with brand `<title>`, favicon, OG placeholder block,
 * `application-name`, and (on Dalton builds only) standalone web app tags.
 */
export function transformBrandIndexHtml(
  html: string,
  env: Record<string, string | undefined>,
): string {
  const name = resolveBuildBrandName(env);
  if (!name) return html;
  const everflow = (env.VITE_BRAND_MARK || '').trim() === 'everflow';
  const safeName = escapeHtmlAttr(name);
  let out = html.replace(/<title>[^<]*<\/title>/, `<title>${safeName}</title>`);
  if (everflow) {
    out = out.replace('href="/logo-favicon.svg"', 'href="/everflow/favicon.svg"');
  }
  const meta = [
    buildOgPlaceholderBlock(name),
    `<meta name="application-name" content="${safeName}" />`,
  ];
  if (resolveBuildPwaProfile(env)) {
    meta.push(
      `<link rel="manifest" href="/${MANIFEST_FILE}" />`,
      `<link rel="apple-touch-icon" sizes="180x180" href="/${PWA_APPLE_TOUCH_ICON_FILE}" />`,
      `<meta name="mobile-web-app-capable" content="yes" />`,
      `<meta name="apple-mobile-web-app-capable" content="yes" />`,
      `<meta name="apple-mobile-web-app-status-bar-style" content="default" />`,
      `<meta name="apple-mobile-web-app-title" content="${safeName}" />`,
      `<meta name="theme-color" media="(prefers-color-scheme: light)" content="${PWA_THEME_COLOR_LIGHT}" />`,
      `<meta name="theme-color" media="(prefers-color-scheme: dark)" content="${PWA_THEME_COLOR_DARK}" />`,
    );
  }
  return out.replace('</head>', `    ${meta.join('\n    ')}\n  </head>`);
}

/**
 * Vite plugin factory used by `web/vite.config.js`.
 */
export function brandIndexHtmlPlugin(
  env: Record<string, string | undefined>,
): BrandIndexHtmlPlugin | null {
  if (!resolveBuildBrandName(env)) return null;
  return {
    name: 'dalton-brand-index-html',
    transformIndexHtml(html: string) {
      return transformBrandIndexHtml(html, env);
    },
  };
}
