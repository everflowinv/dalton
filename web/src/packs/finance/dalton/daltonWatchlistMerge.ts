import { quoteKey, roundQuote2, type QuoteRow } from '@/lib/quotes';
import {
  parsePriceTimestampMs,
  shouldPreferIncomingPrice,
} from '@/lib/dalton/quotes/quoteMerge';
import { extractSelectedPriceTradeTsMs } from './quoteMerge';
import type { PersonalWatchlistCompany, WatchlistMetricRow } from '@/lib/dalton/watchlist';

/**
 * Merge live per-symbol quotes from the shared `useQuotes` cache with `/metrics` rows.
 *
 * - Real-time quote columns (`price`, `chg_1d`, `currency`) hydrate immediately from
 *   `useQuotes` before `/api/v1/dalton/watchlist/metrics` resolves.
 * - When both exist: compare trade timestamps (`price_ts` vs quote `live_tick_at`/`as_of`)
 *   and pick the newer price & 1D change; ties favor `/metrics`.
 * - A `/metrics` row backed only by `price_source: 'daily_close'` NEVER overwrites a live
 *   `useQuotes` price.
 * - Private/unlisted companies never inherit quote prices.
 */
export function mergeQuotesIntoWatchlistMetrics(
  companies: readonly PersonalWatchlistCompany[],
  metrics: Record<string, WatchlistMetricRow>,
  quotes: Record<string, QuoteRow | undefined>,
): Record<string, WatchlistMetricRow> {
  const out: Record<string, WatchlistMetricRow> = { ...metrics };
  for (const company of companies) {
    const ticker = company.ticker;
    const metric = metrics[ticker];
    if (company.is_private || metric?.is_private) continue;

    const quote = quotes[quoteKey(ticker)];
    if (!quote) continue;

    const rawPrice =
      typeof quote.price === 'number' && Number.isFinite(quote.price) ? quote.price : null;
    const prevClose =
      typeof quote.previous_close === 'number' &&
      Number.isFinite(quote.previous_close) &&
      quote.previous_close > 0
        ? quote.previous_close
        : null;
    const unprinted = rawPrice == null && prevClose != null;
    const quotePrice = unprinted ? prevClose : rawPrice;

    let quoteChg1d: number | null = null;
    if (unprinted) {
      quoteChg1d = 0;
    } else if (typeof quote.change_percent === 'number' && Number.isFinite(quote.change_percent)) {
      quoteChg1d = quote.change_percent;
    } else if (quotePrice != null && prevClose != null) {
      quoteChg1d = roundQuote2(((quotePrice - prevClose) / prevClose) * 100);
    }
    const quoteCurrencyCode = quote.currency ?? null;
    const quoteTs = extractSelectedPriceTradeTsMs(quote, quotePrice);
    const quotePriceSource = quote.source === 'daily' ? 'daily_close' : 'snapshot';

    if (!metric) {
      if (quotePrice == null && quoteChg1d == null && quoteCurrencyCode == null) continue;
      out[ticker] = {
        ticker,
        is_private: false,
        status: quotePrice != null ? 'ok' : 'warming',
        price: quotePrice,
        price_source: quotePrice != null ? 'snapshot' : null,
        price_ts: quoteTs,
        currency: quoteCurrencyCode,
        chg_1d: quoteChg1d,
        chg_1w: null,
        chg_1m: null,
        chg_3m: null,
        chg_ytd: null,
        chg_1y: null,
        high_52w: null,
        low_52w: null,
        position_52w: null,
        rsi_14d: null,
        rsi_30d: null,
        vol_ratio_5_20: null,
        market_cap: null,
        market_cap_currency: quoteCurrencyCode,
        next_earnings: null,
      };
      continue;
    }

    if (metric.price == null) {
      if (quotePrice != null || quoteChg1d != null || quoteCurrencyCode != null) {
        out[ticker] = {
          ...metric,
          status: quotePrice != null ? 'ok' : metric.status,
          price: quotePrice ?? metric.price,
          price_source: quotePrice != null ? 'snapshot' : (metric.price_source ?? null),
          price_ts: quotePrice != null ? (quoteTs ?? metric.price_ts ?? null) : (metric.price_ts ?? null),
          currency: metric.currency ?? quoteCurrencyCode,
          chg_1d: quoteChg1d ?? metric.chg_1d,
          market_cap_currency: metric.market_cap_currency ?? quoteCurrencyCode,
        };
      }
      continue;
    }

    // Both `/metrics` and `useQuotes` have prices:
    // Use the unified selected-price trade-timestamp merge rule; ties preserve `/metrics`.
    const quoteWins = shouldPreferIncomingPrice(
      {
        price: metric.price,
        tradeTsMs: parsePriceTimestampMs(metric.price_ts),
        priceSource: metric.price_source ?? null,
      },
      {
        price: quotePrice,
        tradeTsMs: quoteTs,
        priceSource: quotePriceSource,
      },
      'existing',
    );

    if (quoteWins) {
      out[ticker] = {
        ...metric,
        status: 'ok',
        price: quotePrice,
        price_source: 'snapshot',
        price_ts: quoteTs ?? metric.price_ts ?? null,
        chg_1d: quoteChg1d ?? metric.chg_1d,
        currency: metric.currency ?? quoteCurrencyCode,
        market_cap_currency: metric.market_cap_currency ?? quoteCurrencyCode,
      };
    } else if (metric.currency == null && quoteCurrencyCode != null) {
      out[ticker] = {
        ...metric,
        currency: quoteCurrencyCode,
        market_cap_currency: metric.market_cap_currency ?? quoteCurrencyCode,
      };
    }
  }
  return out;
}
