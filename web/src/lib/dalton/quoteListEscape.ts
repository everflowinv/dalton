/**
 * Shared Escape guard for drawers hosting an inner sub-panel (such as QuoteListAdd):
 * when Escape originates inside `[${attr}]`, leave it to that panel instead of closing the drawer.
 */
export function preventEscapeInsideAttr(event: KeyboardEvent, attr: string): void {
  if (event.target instanceof Element && event.target.closest(`[${attr}]`)) {
    event.preventDefault();
  }
}
