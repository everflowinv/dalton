import { useLayoutEffect } from 'react';
import { applyPreviewTextSize } from '@/lib/dalton/previewTextSize';
import './previewTextSize.css';

/** Applies the stored Markdown preview text size to the root element on mount. */
export function usePreviewTextSize(): void {
  useLayoutEffect(() => {
    applyPreviewTextSize();
  }, []);
}
