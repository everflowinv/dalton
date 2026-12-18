import { displaySpelling } from '@/lib/bars/exchanges';

/**
 * Route-level reveal gate for MarketView's persisted `returnTo` parameter.
 *
 * Dalton keeps `returnTo` in the URL so switching MarketView tabs preserves
 * each tab's return link. Keying on `(symbol, returnTo)` ensures:
 * - Changing `?tf=` on the same ticker's route yields the same key and never
 *   re-expands a chat panel the user explicitly hid.
 * - Switching to another ticker's tab carrying the same `returnTo` yields a
 *   new key and reveals chat once for that tab.
 * - Aliases of one ticker (600519.SS / 600519.SH) share a key via
 *   `displaySpelling`, so re-selecting the same stock never re-expands chat.
 */
export function marketReturnRevealKey(
  symbol: string | null | undefined,
  returnTo: string | null | undefined,
): string | null {
  if (!returnTo) return null;
  return `${symbol ? displaySpelling(symbol) : ''}::${returnTo}`;
}

export function consumeMarketReturnReveal(
  handledKeyRef: { current: string | null },
  symbol: string | null | undefined,
  returnTo: string | null | undefined,
): boolean {
  const nextKey = marketReturnRevealKey(symbol, returnTo);
  if (nextKey === handledKeyRef.current) return false;
  handledKeyRef.current = nextKey;
  return nextKey !== null;
}
