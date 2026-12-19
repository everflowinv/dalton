import type { PersonalWatchlistCompany, PersonalWatchlistSummary, WatchlistTier } from './watchlist';
import { api } from '@/api/client';
import { queryKeys } from '@/lib/queryKeys';

/**
 * The personal watchlist query and its ordering, apart from `watchlist.ts`
 * so that code which only needs the list (the getting-started checklist)
 * does not pull the quote and market modules that file imports.
 */
export async function fetchPersonalWatchlist(): Promise<PersonalWatchlistSummary> {
  const { data } = await api.get<PersonalWatchlistSummary>('/api/v1/dalton/watchlist');
  return data;
}

export function flattenWatchlistCompanies(
  summary: PersonalWatchlistSummary | null | undefined,
): PersonalWatchlistCompany[] {
  if (!summary) return [];
  const rawAll: PersonalWatchlistCompany[] = [
    ...(summary.core ?? []),
    ...(summary.watch ?? []),
    ...(summary.radar ?? []),
  ];
  // Normalize nested `workspace.workspace_id` into top-level `workspace_id`
  const all = rawAll.map((c) => ({
    ...c,
    workspace_id: c.workspace_id ?? c.workspace?.workspace_id ?? null,
  }));
  const tierRank: Record<WatchlistTier, number> = { core: 0, watch: 1, radar: 2 };
  return all.sort((a, b) => {
    const pinDiff = Number(Boolean(b.is_pinned)) - Number(Boolean(a.is_pinned));
    if (pinDiff !== 0) return pinDiff;
    const tDiff = (tierRank[a.tier] ?? 9) - (tierRank[b.tier] ?? 9);
    if (tDiff !== 0) return tDiff;
    const orderDiff = (a.sort_order ?? 0) - (b.sort_order ?? 0);
    if (orderDiff !== 0) return orderDiff;
    return a.ticker.localeCompare(b.ticker);
  });
}

/** One definition of the personal watchlist query, shared by every reader. */
export const personalWatchlistQuery = {
  queryKey: queryKeys.dalton.watchlist(),
  queryFn: fetchPersonalWatchlist,
  staleTime: 30_000,
  retry: 1,
} as const;

