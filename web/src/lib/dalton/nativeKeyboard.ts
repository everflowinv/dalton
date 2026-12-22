/**
 * Reads the software-keyboard flag pushed by the Android shell when the native
 * container shrinks above the IME (leaving `document.clientHeight === visualViewport.height`).
 */
export function isNativeKeyboardUp(): boolean {
  if (typeof window === 'undefined') return false;
  return Boolean((window as { __daltonKeyboardOpen?: boolean }).__daltonKeyboardOpen);
}
