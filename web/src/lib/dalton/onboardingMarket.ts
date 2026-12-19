import { useCallback, useContext, useEffect, useRef } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { isDaltonBuild } from '@/config/brand';
import type { PersonalWatchlistSummary } from '@/lib/dalton/watchlist';
import {
  fetchPersonalWatchlist,
  flattenWatchlistCompanies,
  personalWatchlistQuery,
} from '@/lib/dalton/watchlistQuery';
import type { GettingStartedTaskDef } from '@/pages/Onboarding/registry/types';

export const DALTON_DEFAULT_MARKET_SYMBOL = 'SPY';

/**
 * Resolve the first listed (non-private) ticker from a member's Dalton
 * personal watchlist, preserving pin/tier/sort order.
 */
export function resolveFirstWatchlistSymbol(
  summary: PersonalWatchlistSummary | null | undefined,
): string | null {
  const companies = flattenWatchlistCompanies(summary);
  for (const company of companies) {
    if (company.is_private) continue;
    const ticker = String(company.ticker ?? '').trim();
    if (ticker) return ticker;
  }
  return null;
}

/**
 * In Dalton builds, `/market` without `?symbol=` shows the personal watchlist
 * instead of a chart. Route the getting-started `market` task directly to a
 * chart page using the member's first watchlist ticker, or `SPY` as fallback.
 */
export function resolveDaltonMarketTaskTarget(
  summary: PersonalWatchlistSummary | null | undefined,
): string {
  const symbol = resolveFirstWatchlistSymbol(summary) ?? DALTON_DEFAULT_MARKET_SYMBOL;
  // Base code may not import the finance pack; `/market?symbol=` is the chart page's public route.
  return `/market?${new URLSearchParams({ symbol }).toString()}`;
}

/**
 * Click-time task navigator for the getting-started checklist.
 * In Dalton builds, clicking the `market` task fetches the personal watchlist
 * fresh (joining any request already in flight) before picking a symbol, so a
 * cold or refreshing cache never falls back to `SPY` early. Any later click
 * supersedes a pending one. Non-Dalton builds and all other tasks navigate
 * synchronously.
 */
export function useDaltonTaskNavigate(
  navigate: (to: string) => void,
): (def: GettingStartedTaskDef, targetUrl: string) => void {
  const queryClient = useContext(QueryClientContext);
  const mountedRef = useRef(true);
  const seqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  return useCallback(
    (def: GettingStartedTaskDef, targetUrl: string) => {
      const seq = ++seqRef.current;
      if (!isDaltonBuild || def.id !== 'market') {
        navigate(targetUrl);
        return;
      }
      const load = queryClient
        ? queryClient.fetchQuery({ ...personalWatchlistQuery, staleTime: 0 })
        : fetchPersonalWatchlist();
      void load
        .then((summary) => resolveDaltonMarketTaskTarget(summary))
        .catch(() => resolveDaltonMarketTaskTarget(
          queryClient?.getQueryData<PersonalWatchlistSummary>(personalWatchlistQuery.queryKey) ?? null,
        ))
        .then((resolved) => {
          if (mountedRef.current && seqRef.current === seq) {
            navigate(resolved);
          }
        });
    },
    [navigate, queryClient],
  );
}
