export interface HtmlFullscreenPad {
  x: number;
  top: number;
  bottom: number;
}

export interface HtmlFullscreenViewport {
  width: number;
  height: number;
  safeAreaBottom?: number;
}

export interface HtmlFullscreenNarrowMetrics {
  pad: HtmlFullscreenPad;
  maxWidth: number;
}

/**
 * Tighter sheet margin and frame inset on phone-width viewports (< 640px) so
 * expanded HTML widgets stay near full-width (>= 360px effective iframe width
 * on 390px and 375px screens) and factor the bottom safe-area inset directly
 * into layout height, scroll threshold, and expand animation.
 */
const MOBILE_SHEET_MARGIN = 4;
const MOBILE_PAD_X = 2;
const MOBILE_PAD_TOP = 6;
const MOBILE_PAD_BOTTOM = 8;

let cachedInsetKey = '';
let cachedInsetPx = 0;

export function readSafeAreaInsetBottom(): number {
  if (
    typeof window === 'undefined' ||
    typeof document === 'undefined' ||
    !document.body ||
    typeof getComputedStyle !== 'function'
  ) {
    return 0;
  }
  const key = `${window.innerWidth}x${window.innerHeight}`;
  if (key === cachedInsetKey) return cachedInsetPx;
  const probe = document.createElement('div');
  probe.style.cssText =
    'position:fixed;visibility:hidden;pointer-events:none;padding-bottom:env(safe-area-inset-bottom,0px)';
  document.body.appendChild(probe);
  const px = parseFloat(getComputedStyle(probe).paddingBottom);
  probe.remove();
  cachedInsetKey = key;
  cachedInsetPx = Number.isFinite(px) && px > 0 ? Math.ceil(px) : 0;
  return cachedInsetPx;
}

export function resolveMobileFullscreenMetrics(
  viewport: HtmlFullscreenViewport,
  narrow: boolean,
  defaultPad: HtmlFullscreenPad,
  defaultMaxWidth: number,
): HtmlFullscreenNarrowMetrics {
  if (!narrow) {
    return { pad: defaultPad, maxWidth: defaultMaxWidth };
  }
  const safeBottom = Math.max(0, Math.ceil(viewport.safeAreaBottom ?? 0));
  return {
    pad: { x: MOBILE_PAD_X, top: MOBILE_PAD_TOP, bottom: Math.max(MOBILE_PAD_BOTTOM, safeBottom) },
    maxWidth: Math.max(0, viewport.width - 2 * MOBILE_SHEET_MARGIN),
  };
}
