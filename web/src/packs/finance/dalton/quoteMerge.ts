/**
 * Unified selected-price trade timestamp extraction and freshness merge rules
 * shared across REST backfill (`QuoteBatcher`), WS write-through (`writeQuoteFromWs`),
 * and `/api/v1/dalton/watchlist/metrics` merging.
 */
import type { QuoteRow } from '@/lib/quotes/quoteBatcher';
import type { WsQuoteFields } from '@/lib/quotes/quoteWriteThrough';
import {
  parsePriceTimestampMs,
  shouldPreferIncomingPrice,
  type PricedCandidate,
  type PriceSourceKind,
} from '@/lib/dalton/quotes/quoteMerge';

/**
 * Extract the trade print timestamp (Unix ms) corresponding to the selected price
 * on a `QuoteRow`.
 *
 * - Live WS write-through rows carry `live_tick_at` stamped directly for `price`.
 * - Extended-hours enriched rows (`regular_only === false`) whose `price` is the
 *   regular session close carry its print time in `regular_as_of` (while `as_of`
 *   tracks the extended-hours print).
 * - Ginlix rows separate `last_trade_at` from composite `as_of` (which can advance
 *   on bid/ask `last_quote` updates without any trade). When `last_trade_price` is
 *   present and differs from the selected `price` (e.g. `price` is an earlier
 *   `session.close` while `last_trade` is an odd-lot or extended-hours print),
 *   `last_trade_at` does not stamp `price`; only `regular_as_of` (if known) does.
 * - Other providers (FMP, yfinance regular, CN/tushare) stamp the trade print time
 *   in `as_of` / `timestamp`.
 */
export function extractSelectedPriceTradeTsMs(
  quote: QuoteRow,
  selectedPrice?: number | null,
): number | null {
  const record = quote as Record<string, unknown>;
  const liveTickTs = parsePriceTimestampMs(quote.live_tick_at);
  if (liveTickTs != null) return liveTickTs;

  const rawPrice =
    typeof quote.price === 'number' && Number.isFinite(quote.price) ? quote.price : null;
  const effPrice = selectedPrice !== undefined ? selectedPrice : rawPrice;
  const regularAsOf = parsePriceTimestampMs(quote.regular_as_of ?? record.regular_as_of);

  // Unprinted pre-market row whose displayed price fell back to previous_close:
  // today's composite `as_of` / `last_trade_at` is not previous_close's trade time.
  if (rawPrice == null) {
    return regularAsOf;
  }

  if (record.regular_only === false) {
    return regularAsOf;
  }

  if (record.regular_only === true && regularAsOf != null) {
    return regularAsOf;
  }

  const isGinlix = quote.source === 'langalpha-data' || quote.source === 'ginlix-data';
  if (isGinlix) {
    const lastTradeAt = parsePriceTimestampMs(quote.last_trade_at ?? record.last_trade_at);
    const lastTradePrice =
      typeof quote.last_trade_price === 'number' && Number.isFinite(quote.last_trade_price)
        ? quote.last_trade_price
        : null;
    if (lastTradeAt != null) {
      if (lastTradePrice == null || effPrice == null || Math.abs(effPrice - lastTradePrice) <= 1e-6) {
        return lastTradeAt;
      }
      return regularAsOf;
    }
    return regularAsOf;
  }

  return (
    parsePriceTimestampMs(quote.as_of) ??
    parsePriceTimestampMs(record.timestamp) ??
    parsePriceTimestampMs(record.updated_at) ??
    parsePriceTimestampMs(quote.freshness?.actual_latest)
  );
}

function quotePriceCandidateForCache(row: QuoteRow): PricedCandidate {
  const rawPrice =
    typeof row.price === 'number' && Number.isFinite(row.price) ? row.price : null;
  const priceSource: PriceSourceKind = row.source === 'daily' ? 'daily_close' : 'snapshot';
  if (rawPrice != null) {
    return {
      price: rawPrice,
      tradeTsMs: extractSelectedPriceTradeTsMs(row, rawPrice),
      priceSource,
    };
  }
  const lastMin =
    typeof row.last_minute_close === 'number' && Number.isFinite(row.last_minute_close)
      ? row.last_minute_close
      : null;
  if (lastMin != null) {
    const record = row as Record<string, unknown>;
    const extTradeTs =
      parsePriceTimestampMs(row.live_tick_at) ??
      parsePriceTimestampMs(row.last_trade_at ?? record.last_trade_at) ??
      (row.source === 'langalpha-data' || row.source === 'ginlix-data' ? null : parsePriceTimestampMs(row.as_of));
    return {
      price: lastMin,
      tradeTsMs: extTradeTs,
      priceSource,
    };
  }
  const prevClose =
    typeof row.previous_close === 'number' && Number.isFinite(row.previous_close) && row.previous_close > 0
      ? row.previous_close
      : null;
  return {
    price: prevClose,
    tradeTsMs: extractSelectedPriceTradeTsMs(row, prevClose),
    priceSource,
  };
}

/**
 * Merge a REST snapshot row from `QuoteBatcher` into an existing shared cache entry
 * without letting an older REST trade (or bid/ask-only `as_of`) overwrite a newer
 * WS or cached trade price.
 */
export function mergeRestQuoteRow(
  prev: QuoteRow | null | undefined,
  incoming: QuoteRow,
): QuoteRow {
  if (!prev) return incoming;

  const prevRecord = prev as Record<string, unknown>;
  const incomingRecord = incoming as Record<string, unknown>;
  const incomingIsRegularOnly = incomingRecord.regular_only === true;
  const prevHasLiveWs = prev.live_tick_at != null;
  // Exempt only regular-only snapshots without `regular_as_of` (e.g. a Yahoo
  // pre-market fallback whose `as_of` is the fetch time, not a trade). Sources
  // whose regular print is timed set `regular_as_of` (Yahoo enrich, FMP) and
  // compare by trade time.
  const incomingRegularUntimed =
    incomingIsRegularOnly &&
    parsePriceTimestampMs(incoming.regular_as_of ?? incomingRecord.regular_as_of) == null;

  // The same source moving its previous close has started a session that the held
  // trade's change was not measured in (as upstream's `underNewerTrade` reads it).
  if (
    !incomingRegularUntimed &&
    incoming.source === prev.source &&
    typeof incoming.previous_close === 'number' &&
    typeof prev.previous_close === 'number' &&
    incoming.previous_close !== prev.previous_close
  ) {
    return incoming;
  }

  const existingCand = quotePriceCandidateForCache(prev);
  const incomingCand = quotePriceCandidateForCache(incoming);
  const tieBreaker = prevHasLiveWs ? 'existing' : 'incoming';

  // Regular-only REST snapshots (e.g. Yahoo/FMP fallback carrying yesterday's close)
  // never participate in newer-timestamp replacement against a live WS print.
  if (
    !(incomingRegularUntimed && prevHasLiveWs) &&
    shouldPreferIncomingPrice(existingCand, incomingCand, tieBreaker)
  ) {
    return incoming;
  }

  // Keep existing newer price, 1D move, and its own provenance/trade timestamp
  // fields (dropping incoming ones that prev does not carry) while refreshing
  // non-price REST metadata (name, OHLC, volume).
  const merged: QuoteRow = {
    ...incoming,
    price: prev.price,
    change: prev.change,
    change_percent: prev.change_percent,
  };
  const mergedRecord = merged as Record<string, unknown>;
  const priceMetaKeys = [
    'source',
    'as_of',
    'tier',
    'last_trade_at',
    'last_trade_price',
    'regular_as_of',
    'regular_only',
    'live_tick_at',
    'liveTrade',
  ] as const;
  for (const key of priceMetaKeys) {
    if (prevRecord[key] !== undefined) {
      mergedRecord[key] = prevRecord[key];
    } else {
      delete mergedRecord[key];
    }
  }
  // A REST row's own official close wins; the WS anchor fills in only when it has none.
  if (merged.regular_close == null && prev.regular_close != null) {
    merged.regular_close = prev.regular_close;
  }

  // Only keep prev's extended-hours last_minute_close when prev's live WS tick
  // is at least as new as incoming's extended-hours print time; otherwise adopt
  // incoming's last_minute_close and extended-hours fields. Regular-only snapshots
  // carry no extended-hours print, so they never clear prev's live WS minute close.
  const prevLiveTickTs = parsePriceTimestampMs(prev.live_tick_at);
  const incomingExtTs = incomingIsRegularOnly
    ? null
    : (parsePriceTimestampMs(incoming.last_trade_at ?? incomingRecord.last_trade_at) ??
        parsePriceTimestampMs(incoming.as_of));
  const keepPrevLastMinuteClose =
    prev.last_minute_close != null &&
    prevLiveTickTs != null &&
    (incomingExtTs == null || prevLiveTickTs >= incomingExtTs);
  if (keepPrevLastMinuteClose) {
    merged.last_minute_close = prev.last_minute_close;
  } else if (prevLiveTickTs != null && incomingExtTs != null && prevLiveTickTs < incomingExtTs) {
    merged.last_minute_close = incoming.last_minute_close ?? null;
  }
  return merged;
}

/**
 * Merge live WS fields into an existing shared cache entry using the same trade-timestamp
 * comparison rule as REST backfill and `/metrics`. Undefined when the cached print is
 * newer, so the entry isn't written and its age still shows.
 */
export function mergeWsQuoteRow(
  prev: QuoteRow,
  key: string,
  fields: WsQuoteFields,
): QuoteRow | undefined {
  const wsTs = parsePriceTimestampMs(fields.timestamp) ?? Date.now();
  const prevRecordWs = prev as Record<string, unknown>;
  const prevIsRegularOnly =
    prevRecordWs.regular_only === true &&
    prev.live_tick_at == null &&
    parsePriceTimestampMs(prev.regular_as_of ?? prevRecordWs.regular_as_of) == null;
  const existingCand = quotePriceCandidateForCache(prev);
  const incomingCand: PricedCandidate = {
    price: Number.isFinite(fields.price) ? fields.price : null,
    tradeTsMs: wsTs,
    priceSource: 'snapshot',
  };

  if (!prevIsRegularOnly && !shouldPreferIncomingPrice(existingCand, incomingCand, 'incoming')) {
    return undefined;
  }

  return {
    ...prev,
    symbol: prev.symbol ?? key,
    ...(prev.source === 'daily' ? { source: 'ws' } : {}),
    price: fields.price,
    ...(fields.liveTrade && { liveTrade: fields.liveTrade }),
    // A frame is a minute aggregate: its close is the row's last minute close,
    // which an extended-hours row prints as its session price.
    last_minute_close: fields.price,
    ...(fields.change != null && fields.changePercent != null
      ? { change: fields.change, change_percent: fields.changePercent }
      : {}),
    live_tick_at: wsTs,
  };
}
