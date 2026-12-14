import type { CSSProperties } from 'react';

/** Visual-viewport max-height shared by a keyboard-aware mobile ModalShell panel and its measured box. */
export const MOBILE_KEYBOARD_SHEET_MAX_HEIGHT =
  'min(90dvh, calc(var(--visual-viewport-height, 100dvh) - 1rem))';

export interface ModalShellKeyboardLayout {
  enabled: boolean;
  dataSheet: '' | undefined;
  backdropClass: string | undefined;
  panelClass: string;
  panelStyle: CSSProperties | undefined;
  measuredMaxHeight: string;
  bodyClass: string;
  bodyStyle: CSSProperties | undefined;
}

/**
 * Mobile visual-viewport keyboard adaptation for opt-in `ModalShell` form dialogs.
 *
 * When enabled on a phone, the outer panel becomes the sole vertical scroll container
 * so the body and footer share one scroll area (avoiding nested scroll trapping in
 * short viewports), while the disabled path preserves upstream classes and styles verbatim.
 */
export function modalShellKeyboardLayout(
  isMobile: boolean,
  keyboardAware: boolean,
): ModalShellKeyboardLayout {
  const enabled = isMobile && keyboardAware;
  if (!enabled) {
    return {
      enabled: false,
      dataSheet: undefined,
      backdropClass: undefined,
      panelClass: 'overflow-clip',
      panelStyle: undefined,
      measuredMaxHeight: isMobile ? '90dvh' : '85vh',
      bodyClass: 'min-h-0 flex-1 overflow-y-auto flex flex-col',
      bodyStyle: { overscrollBehaviorY: 'contain' },
    };
  }
  return {
    enabled: true,
    dataSheet: '',
    backdropClass:
      'pt-[var(--visual-viewport-offset-top,0px)] pb-[var(--visual-viewport-bottom-offset,var(--keyboard-overlap,0px))]',
    panelClass: 'overflow-y-auto overflow-x-clip',
    panelStyle: {
      maxHeight: MOBILE_KEYBOARD_SHEET_MAX_HEIGHT,
      overscrollBehaviorY: 'contain',
    },
    measuredMaxHeight: MOBILE_KEYBOARD_SHEET_MAX_HEIGHT,
    bodyClass: 'flex flex-col',
    bodyStyle: undefined,
  };
}
