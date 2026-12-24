import { QueryClient } from '@tanstack/react-query';
import { waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { renderHookWithProviders } from '@/test/utils';
import { listWatchlistItems, listWatchlists, getPortfolio } from '@/pages/Dashboard/utils/api';
import { useOwnTickers } from '@/packs/finance/palette/useOwnTickers';

vi.mock('@/pages/Dashboard/utils/api', () => ({
  getPortfolio: vi.fn(),
  listWatchlists: vi.fn(),
  listWatchlistItems: vi.fn(),
}));

it('excludes private watchlist items from palette own tickers while keeping listed items', async () => {
  vi.clearAllMocks();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(getPortfolio).mockResolvedValue({ holdings: [] });
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'wl-1' }] });
  vi.mocked(listWatchlistItems).mockResolvedValue({
    items: [
      { watchlist_item_id: '1', symbol: 'LISTED', instrument_type: 'stock', name: 'Listed Co' },
      { watchlist_item_id: '2', symbol: 'UNLISTED', instrument_type: 'private', name: 'Unlisted Co' },
      { watchlist_item_id: '3', symbol: 'UNLISTED2', instrument_type: 'PRIVATE', name: 'Unlisted Two' },
    ],
  });

  const { result } = renderHookWithProviders(() => useOwnTickers(true, []), { queryClient });

  await waitFor(() => {
    expect(result.current.map((h) => h.symbol)).toEqual(['LISTED']);
  });
});
