/**
 * Per-device text size and line height for Markdown file previews, stamped as
 * `--preview-font-size` and `--preview-line-height` on the root element so
 * open previews update immediately without re-rendering.
 */

export const PREVIEW_TEXT_SIZES = ['standard', 'large', 'larger'] as const;
export type PreviewTextSize = (typeof PREVIEW_TEXT_SIZES)[number];

export interface PreviewTextSizeSpec {
  readonly fontSize: string;
  readonly lineHeight: string;
}

export const PREVIEW_TEXT_SIZE_SPECS: Record<PreviewTextSize, PreviewTextSizeSpec> = {
  standard: { fontSize: '0.875rem', lineHeight: 'calc(1.25 / 0.875)' },
  large: { fontSize: '1rem', lineHeight: '1.7' },
  larger: { fontSize: '1.125rem', lineHeight: '1.8' },
};

const STORAGE_KEY = 'previewTextSize';

function normalizePreviewTextSize(value: unknown): PreviewTextSize {
  return PREVIEW_TEXT_SIZES.find((size) => size === value) ?? 'standard';
}

export function getPreviewTextSize(): PreviewTextSize {
  try {
    return normalizePreviewTextSize(localStorage.getItem(STORAGE_KEY));
  } catch {
    return 'standard';
  }
}

export function applyPreviewTextSize(value: PreviewTextSize = getPreviewTextSize()): void {
  if (typeof document === 'undefined') return;
  const spec = PREVIEW_TEXT_SIZE_SPECS[normalizePreviewTextSize(value)];
  document.documentElement.style.setProperty('--preview-font-size', spec.fontSize);
  document.documentElement.style.setProperty('--preview-line-height', spec.lineHeight);
}

export function setPreviewTextSize(value: PreviewTextSize): void {
  const normalized = normalizePreviewTextSize(value);
  applyPreviewTextSize(normalized);
  try {
    localStorage.setItem(STORAGE_KEY, normalized);
  } catch {
    // Ignore storage failures (e.g. private browsing quota)
  }
}
