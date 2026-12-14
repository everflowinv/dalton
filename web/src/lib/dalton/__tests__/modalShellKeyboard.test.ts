import { describe, expect, it } from 'vitest';
import {
  MOBILE_KEYBOARD_SHEET_MAX_HEIGHT,
  modalShellKeyboardLayout,
} from '../modalShellKeyboard';

describe('modalShellKeyboardLayout', () => {
  it('preserves upstream layout verbatim when disabled on desktop or mobile', () => {
    expect(modalShellKeyboardLayout(false, false)).toEqual({
      enabled: false,
      dataSheet: undefined,
      backdropClass: undefined,
      panelClass: 'overflow-clip',
      panelStyle: undefined,
      measuredMaxHeight: '85vh',
      bodyClass: 'min-h-0 flex-1 overflow-y-auto flex flex-col',
      bodyStyle: { overscrollBehaviorY: 'contain' },
    });

    expect(modalShellKeyboardLayout(false, true)).toEqual({
      enabled: false,
      dataSheet: undefined,
      backdropClass: undefined,
      panelClass: 'overflow-clip',
      panelStyle: undefined,
      measuredMaxHeight: '85vh',
      bodyClass: 'min-h-0 flex-1 overflow-y-auto flex flex-col',
      bodyStyle: { overscrollBehaviorY: 'contain' },
    });

    expect(modalShellKeyboardLayout(true, false)).toEqual({
      enabled: false,
      dataSheet: undefined,
      backdropClass: undefined,
      panelClass: 'overflow-clip',
      panelStyle: undefined,
      measuredMaxHeight: '90dvh',
      bodyClass: 'min-h-0 flex-1 overflow-y-auto flex flex-col',
      bodyStyle: { overscrollBehaviorY: 'contain' },
    });
  });

  it('uses one shared visualViewport maxHeight and single outer panel scroll on mobile when enabled', () => {
    const layout = modalShellKeyboardLayout(true, true);
    expect(layout.enabled).toBe(true);
    expect(layout.dataSheet).toBe('');
    expect(layout.backdropClass).toContain('--visual-viewport-offset-top');
    expect(layout.backdropClass).toContain('--visual-viewport-bottom-offset');
    expect(layout.panelClass).toBe('overflow-y-auto overflow-x-clip');
    expect(layout.panelStyle).toEqual({
      maxHeight: MOBILE_KEYBOARD_SHEET_MAX_HEIGHT,
      overscrollBehaviorY: 'contain',
    });
    expect(layout.measuredMaxHeight).toBe(MOBILE_KEYBOARD_SHEET_MAX_HEIGHT);
    expect(layout.bodyClass).toBe('flex flex-col');
    expect(layout.bodyStyle).toBeUndefined();
  });
});
