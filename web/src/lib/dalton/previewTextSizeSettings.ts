/**
 * Search index entry for the per-device Markdown preview text size preference
 * under Settings -> General -> Display.
 */
export const DALTON_PREVIEW_TEXT_SIZE_SETTINGS = {
  previewTextSize: {
    section: 'general',
    anchor: 'preview-text-size',
    labelKey: 'settings:dalton.previewTextSize',
    descKey: 'settings:dalton.previewTextSizeDesc',
    keywords: '文件 预览 字号 行距 preview text size line height',
  },
} as const;
