/**
 * Verifies Dalton's extended-hours quote export hook on the shared
 * `_holdingsExport` helpers (watchlistExporters / portfolioExporters).
 */
import { describe, expect, it } from 'vitest';
import type { MarketStatusInput } from '@/lib/dalton/quotes/deriveQuoteDisplay';
import type { PortfolioRow } from '@/pages/Dashboard/hooks/usePortfolioData';
import type { WatchlistRow } from '@/pages/Dashboard/hooks/useWatchlistData';
import {
  portfolioExporters,
  watchlistExporters,
} from '@/pages/Dashboard/widgets/definitions/_holdingsExport';

const t = ((key: string, { count }: { count?: number } = {}) => `${key}${count ?? ''}`) as never;
const source = { widgetType: 'personal.portfolioWatchlist', instanceId: 'w1', title: 'List', t };

const postMarketStatus: MarketStatusInput = {
  market: 'extended-hours',
  afterHours: true,
  earlyHours: false,
};

const preMarketStatus: MarketStatusInput = {
  market: 'extended-hours',
  afterHours: false,
  earlyHours: true,
};

describe('holdings export extended-hours quotes', () => {
  it('exports post-market price and change for watchlist rows and full table when marketStatus is after-hours', async () => {
    const rows: WatchlistRow[] = [
      {
        watchlist_item_id: 'a',
        symbol: 'AAPL',
        price: 205,
        change: 5,
        changePercent: 2.5,
        isPositive: true,
        previousClose: 200,
        regularClose: 200,
        regularTradingChange: 2,
        regularTradingChangePercent: 1.0,
        lateTradingChange: 5,
        lateTradingChangePercent: 2.5,
        earlyTradingChangePercent: null,
        currency: 'USD',
        assetClass: 'stock',
        places: 2,
      },
    ];
    const exporters = watchlistExporters(rows, { ...source, tab: 'watchlist', marketStatus: postMarketStatus });

    const full = await exporters.full();
    const exportedRows = (full?.data as { rows: Record<string, unknown>[] }).rows;
    expect(exportedRows[0]).toMatchObject({
      symbol: 'AAPL',
      session: 'post',
      price: 200,
      postMarket: 205,
      postMarketChange: 5,
      postMarketChangePercent: 2.5,
    });
    expect(full?.text).toContain('post-market');

    const row = await exporters.rows?.('a');
    expect(row?.text).toContain('post-market USD 205.00');
    expect((row?.data as { row: Record<string, unknown> }).row).toMatchObject({
      session: 'post',
      postMarket: 205,
    });
  });

  it('exports pre-market price and move for portfolio holdings when marketStatus is early-hours', async () => {
    const rows: PortfolioRow[] = [
      {
        user_portfolio_id: 'p1',
        symbol: 'NVDA',
        quantity: 10,
        average_cost: 100,
        currency: 'USD',
        costCurrency: 'USD',
        price: 123,
        previousClose: 120,
        regularTradingChange: 0,
        regularTradingChangePercent: 0,
        earlyTradingChange: 3,
        earlyTradingChangePercent: 2.5,
        marketValue: 1230,
        unrealizedPlPercent: 23,
        places: 2,
      },
    ];
    const exporters = portfolioExporters(rows, { ...source, tab: 'portfolio', marketStatus: preMarketStatus }, 'en-US');

    const full = await exporters.full();
    const exportedRows = (full?.data as { rows: Record<string, unknown>[] }).rows;
    expect(exportedRows[0]).toMatchObject({
      symbol: 'NVDA',
      session: 'pre',
      preMarket: 123,
      preMarketChange: 3,
      preMarketChangePercent: 2.5,
      unrealizedPlPercent: 23,
    });
    expect(full?.text).toContain('pre-market');

    const row = await exporters.rows?.('p1');
    expect(row?.label).toBe('NVDA · +23.00%');
    expect(row?.text).toContain('pre-market USD 123.00');
  });

  it('preserves regular-hours rows without extended-hours fields when marketStatus is absent', async () => {
    const rows: WatchlistRow[] = [
      {
        watchlist_item_id: 'a',
        symbol: 'MSFT',
        price: 400,
        change: 4,
        changePercent: 1.0,
        isPositive: true,
        previousClose: 396,
        earlyTradingChangePercent: null,
        lateTradingChangePercent: null,
        currency: 'USD',
        assetClass: 'stock',
        places: 2,
      },
    ];
    const full = await watchlistExporters(rows, { ...source, tab: 'watchlist' }).full();
    const exportedRows = (full?.data as { rows: Record<string, unknown>[] }).rows;
    expect(exportedRows[0]?.preMarket).toBeUndefined();
    expect(exportedRows[0]?.postMarket).toBeUndefined();
    expect(exportedRows[0]?.overnight).toBeUndefined();
  });
});
