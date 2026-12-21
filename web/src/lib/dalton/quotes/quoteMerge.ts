/**
 * Pure price-timestamp parsing and freshness comparison rules shared across
 * base watchlist merging and finance-side quote merging.
 */

export type PriceSourceKind = 'snapshot' | 'daily_close';

export interface PricedCandidate {
  price: number | null;
  tradeTsMs: number | null;
  priceSource?: PriceSourceKind | null;
}

/** Parse a Unix sec/ms or ISO timestamp into Unix epoch milliseconds. */
export function parsePriceTimestampMs(ts: unknown): number | null {
  if (ts == null || typeof ts === 'boolean') return null;
  if (typeof ts === 'number') {
    if (!Number.isFinite(ts) || ts <= 0) return null;
    return ts < 1e11 ? Math.round(ts * 1000) : Math.round(ts);
  }
  if (typeof ts === 'string') {
    const trimmed = ts.trim();
    if (!trimmed) return null;
    if (/^\d+(\.\d+)?$/.test(trimmed)) {
      const num = Number(trimmed);
      if (!Number.isFinite(num) || num <= 0) return null;
      return num < 1e11 ? Math.round(num * 1000) : Math.round(num);
    }
    const parsed = Date.parse(trimmed);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
}

/**
 * Shared freshness decision rule used across REST backfill, WS write-through,
 * and `/metrics` merge.
 *
 * Returns `true` when `incoming` should replace `existing`'s price and 1D change.
 */
export function shouldPreferIncomingPrice(
  existing: PricedCandidate,
  incoming: PricedCandidate,
  tieBreaker: 'incoming' | 'existing' = 'incoming',
): boolean {
  if (incoming.price == null) return false;
  if (existing.price == null) return true;

  const existingIsDaily = existing.priceSource === 'daily_close';
  const incomingIsDaily = incoming.priceSource === 'daily_close';
  if (!existingIsDaily && incomingIsDaily) return false;
  if (existingIsDaily && !incomingIsDaily) return true;

  const existingTs = existing.tradeTsMs;
  const incomingTs = incoming.tradeTsMs;
  if (existingTs != null && incomingTs != null) {
    if (incomingTs > existingTs) return true;
    if (incomingTs < existingTs) return false;
    return tieBreaker === 'incoming';
  }
  if (incomingTs != null && existingTs == null) return true;
  if (existingTs != null && incomingTs == null) return false;
  return tieBreaker === 'incoming';
}
