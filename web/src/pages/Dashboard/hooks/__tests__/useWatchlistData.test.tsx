import { QueryClient } from '@tanstack/react-query';
import { act, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { watchlistItemsQuery } from '@/packs/finance/hooks/membershipQueries';
import { renderHookWithProviders } from '@/test/utils';
import { listWatchlistItems, listWatchlists } from '../../utils/api';
import { addWatchlistItem, deleteWatchlistItem } from '../../utils/watchlistItems';
import { useWatchlistData } from '../useWatchlistData';

// DALTON-HOOK(private-ticker-quotes)
const fetchSnapshotBatchMock = vi.hoisted(() => vi.fn());
vi.mock('@/lib/quotes/snapshotApi', () => ({ fetchSnapshotBatch: fetchSnapshotBatchMock }));

vi.mock('../../utils/api', () => ({
  listWatchlists: vi.fn(),
  listWatchlistItems: vi.fn(async () => ({ items: [] })),
}));
vi.mock('../../utils/watchlistItems', () => ({ addWatchlistItem: vi.fn(), deleteWatchlistItem: vi.fn() }));
const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock('@/components/ui/use-toast', () => ({ useToast: () => ({ toast }) }));

it('joins the initial membership read when adding a symbol before it finishes', async () => {
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  vi.mocked(listWatchlists).mockImplementation(async () => {
    await held;
    return { watchlists: [{ watchlist_id: 'wl-main' }] };
  });
  const { result } = renderHookWithProviders(useWatchlistData);
  await waitFor(() => expect(listWatchlists).toHaveBeenCalledTimes(1));
  const item = { symbol: 'MSFT', instrument_type: 'stock' };
  await act(async () => {
    const save = result.current.handleAdd(item);
    expect(listWatchlists).toHaveBeenCalledTimes(1);
    expect(addWatchlistItem).not.toHaveBeenCalled();
    release();
    expect(await save).toBe(true);
  });
  expect(addWatchlistItem).toHaveBeenCalledWith('wl-main', item);
});

it('can save while the first items read is stuck and refreshes membership after the write', async () => {
  vi.clearAllMocks();
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'wl-main' }] });
  vi.mocked(listWatchlistItems).mockReturnValueOnce(new Promise(() => {}));
  const { result } = renderHookWithProviders(useWatchlistData);
  await waitFor(() => expect(listWatchlistItems).toHaveBeenCalled());
  const item = { symbol: 'MSFT', instrument_type: 'stock' };
  await act(async () => {
    expect(await result.current.handleAdd(item)).toBe(true);
  });
  expect(addWatchlistItem).toHaveBeenCalledWith('wl-main', item);
  await waitFor(() => expect(result.current.loaded).toBe(true));
});

it('rechecks the default before adding when the first items read failed', async () => {
  // Keep the list cached across the failed read, as it is in the app.
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'old' }] });
  vi.mocked(listWatchlistItems).mockRejectedValue(new Error('items unavailable'));
  const { result } = renderHookWithProviders(useWatchlistData, { queryClient });
  await waitFor(() => expect(queryClient.getQueryState(watchlistItemsQuery.queryKey)?.status).toBe('error'));

  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'new' }] });
  vi.mocked(listWatchlistItems).mockResolvedValue({ items: [] });
  const item = { symbol: 'MSFT', instrument_type: 'stock' };
  await act(async () => {
    expect(await result.current.handleAdd(item)).toBe(true);
  });
  expect(addWatchlistItem).toHaveBeenLastCalledWith('new', item);
});

it('keeps a cached list measurable when a refresh fails', async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'wl-main' }] });
  vi.mocked(listWatchlistItems).mockResolvedValue({ items: [] });
  const { result, rerender } = renderHookWithProviders(useWatchlistData, { queryClient });
  await waitFor(() => expect(result.current.loaded).toBe(true));

  vi.mocked(listWatchlists).mockRejectedValueOnce(new Error('offline'));
  const { queryKey } = watchlistItemsQuery;
  await act(async () => { await queryClient.refetchQueries({ queryKey }); });
  expect(queryClient.getQueryState(queryKey)?.status).toBe('error');
  rerender();
  expect(result.current.loaded).toBe(true);
});

// DALTON-HOOK(private-ticker-quotes)
it('skips private watchlist items when requesting quotes and keeps their rows without a quote', async () => {
  vi.clearAllMocks();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'wl-main' }] });
  vi.mocked(listWatchlistItems).mockResolvedValue({
    items: [
      { watchlist_item_id: '1', symbol: 'AAPL', instrument_type: 'stock' },
      { watchlist_item_id: '2', symbol: 'PRIVCO', instrument_type: 'private' },
    ],
  });
  fetchSnapshotBatchMock.mockResolvedValue({
    snapshots: [{ symbol: 'AAPL', price: 200, previous_close: 198, currency: 'USD' }],
  });

  const { result } = renderHookWithProviders(useWatchlistData, { queryClient });
  await waitFor(() => expect(result.current.rows).toHaveLength(2));
  await waitFor(() => expect(fetchSnapshotBatchMock).toHaveBeenCalledTimes(1));

  expect(fetchSnapshotBatchMock).toHaveBeenCalledWith('stocks', ['AAPL']);
  await waitFor(() => {
    const bySym = Object.fromEntries(result.current.rows.map((r) => [r.symbol, r]));
    expect(bySym.AAPL.quoteAvailable).toBe(true);
    expect(bySym.PRIVCO.quoteAvailable).toBe(false);
    expect(bySym.PRIVCO.price).toBe(0);
  });
});

// DALTON-HOOK(private-ticker-quotes)
it('sends no quote request when every watchlist item is private while keeping the rows', async () => {
  vi.clearAllMocks();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(listWatchlists).mockResolvedValue({ watchlists: [{ watchlist_id: 'wl-main' }] });
  vi.mocked(listWatchlistItems).mockResolvedValue({
    items: [
      { watchlist_item_id: '1', symbol: 'PRIV1', instrument_type: 'private' },
      { watchlist_item_id: '2', symbol: 'PRIV2', instrument_type: 'PRIVATE' },
    ],
  });

  const { result } = renderHookWithProviders(useWatchlistData, { queryClient });
  await waitFor(() => expect(result.current.loaded).toBe(true));
  await waitFor(() => expect(result.current.loading).toBe(false));
  // Wait past the 50ms quoteBatcher coalescing window to confirm nothing was queued.
  await new Promise((r) => setTimeout(r, 80));

  expect(fetchSnapshotBatchMock).not.toHaveBeenCalled();
  expect(result.current.rows).toHaveLength(2);
  expect(result.current.rows.every((r) => r.quoteAvailable === false)).toBe(true);
});

it('says so when a symbol could not be removed', async () => {
  toast.mockClear();
  vi.mocked(deleteWatchlistItem).mockRejectedValue(new Error('Network Error'));
  const { result } = renderHookWithProviders(useWatchlistData);
  await act(() => result.current.handleDelete('item-1'));
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ variant: 'destructive', title: 'Cannot remove stock' }));
});
