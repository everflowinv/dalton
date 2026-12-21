import { isDaltonBuild } from '@/config/brand';
import { readMarketViewRoute } from '@/pages/MarketView/utils/marketRoute';

/**
 * Whether `/market` shows the Dalton personal watchlist instead of a chart:
 * a Dalton build with neither a symbol nor a saved layout in the address.
 * Kept free of UI imports so the onboarding registry can read it.
 */
export function shouldShowDaltonWatchlist(searchParams: URLSearchParams): boolean {
  return (
    isDaltonBuild
    && !readMarketViewRoute(searchParams).symbol
    && !searchParams.get('layout')?.trim()
  );
}

/**
 * The market intro shows the chart, so in Dalton builds it opens only where
 * `/market` shows a chart, not on the watchlist view.
 */
export function matchDaltonMarketIntroRoute(pathname: string, search = ''): boolean {
  return pathname === '/market' && !shouldShowDaltonWatchlist(new URLSearchParams(search));
}
