// DALTON-HOOK(extended-hours-quotes): Single shared quote display derivation and 2-decimal formatters across Dashboard, MarketView, and agent exports.
import { isUSEquity } from '@/lib/bars/exchanges';
import { isOvernightPrint, type ExtendedHoursType } from '@/lib/bars/marketSession';
import { grouped2 } from '@/lib/format';
import { splitSession, type SessionSplit, type SplitFigures } from '@/packs/finance/quotes/sessionSplit';
import type { ExtendedSessionFields, SnapshotData } from '@/types/market';
import { sessionFields } from '@/lib/quotes/quoteAdapters';
import {
  getExtendedHoursInfo,
  isOvernightSession,
  SESSION_LABEL,
  toExtendedSessionFields,
} from './extendedHoursCore';

export { SESSION_LABEL };

export type MarketStatusInput = Parameters<typeof getExtendedHoursInfo>[0];

export interface QuoteDisplayInput {
  symbol?: string | null;
  price?: number | null;
  change?: number | null;
  changePercent?: number | null;
  change_percent?: number | null;
  previousClose?: number | null;
  previous_close?: number | null;
  /** Secondary previous-close fallback (e.g. OverviewQuote.previousClose), used only for settledClose/settledChange, never to synthesize regularClose. */
  fallbackPreviousClose?: number | null;
  regularClose?: number | null;
  regular_close?: number | null;
  regularTradingChange?: number | null;
  regular_trading_change?: number | null;
  regularTradingChangePercent?: number | null;
  regular_trading_change_percent?: number | null;
  earlyTradingChange?: number | null;
  early_trading_change?: number | null;
  earlyTradingChangePercent?: number | null;
  early_trading_change_percent?: number | null;
  lateTradingChange?: number | null;
  late_trading_change?: number | null;
  lateTradingChangePercent?: number | null;
  late_trading_change_percent?: number | null;
  overnightTradingChange?: number | null;
  overnight_trading_change?: number | null;
  overnightTradingChangePercent?: number | null;
  overnight_trading_change_percent?: number | null;
  lastMinuteClose?: number | null;
  last_minute_close?: number | null;
  lastTradeAt?: number | null;
  last_trade_at?: number | null;
  lastTradePrice?: number | null;
  last_trade_price?: number | null;
  session?: ExtendedSessionFields | null;
  extType?: ExtendedHoursType | null;
  extPrice?: number | null;
  extChange?: number | null;
  extPct?: number | null;
  liveTickAt?: number | null;
  live_tick_at?: number | null;
  regularOnly?: boolean | null;
  regular_only?: boolean | null;
  market_status?: string | null;
  marketStatus?: string | null;
}

export interface LiveTickInput {
  price?: number | null;
  change?: number | null;
  changePercent?: number | null;
  change_percent?: number | null;
  timestamp?: number | null;
  liveTickAt?: number | null;
  live_tick_at?: number | null;
}

export interface QuoteDisplayResult {
  session: 'regular' | ExtendedHoursType;
  mainPrice: number | null;
  mainChange: number | null;
  mainChangePct: number | null;
  extPrice: number | null;
  extChange: number | null;
  extChangePct: number | null;
  extAnchor: number | null;
}

/**
 * Round to 2 decimal places using half-away-from-zero (matching Intl.NumberFormat /
 * grouped2 / formatMoney), so negative half-way values like -0.125 become -0.13
 * everywhere instead of Math.round's -0.12.
 */
export function roundQuote2(value: number): number {
  if (!Number.isFinite(value) || value === 0) return 0;
  const sign = value < 0 ? -1 : 1;
  const rounded = (sign * Math.round((Math.abs(value) + Number.EPSILON) * 100)) / 100;
  return Object.is(rounded, -0) ? 0 : rounded;
}

/**
 * Format a signed percentage to 2 decimal places (`+0.26%`, `-0.13%`, `+0.00%`)
 * using half-away-from-zero rounding across cards, widgets, sidebar, and exports.
 */
export function formatSignedPct2(value: number, locale = 'en-US'): string {
  const rounded = roundQuote2(value);
  const sign = rounded >= 0 ? '+' : '-';
  return `${sign}${grouped2(Math.abs(rounded), locale)}%`;
}

/**
 * Return `price` only when it is a finite live tick printed during the current
 * overnight session; rejects stale after-hours or prior-night ticks.
 */
export function resolveOvernightLivePrice(
  price: number | null | undefined,
  tickTs: number | null | undefined,
  now?: number | Date,
): number | null {
  return typeof price === 'number' && Number.isFinite(price) && isOvernightPrint(tickTs, now)
    ? price
    : null;
}

/**
 * Derive unrounded headline and extended-hours price/change figures from a
 * quote row, venue marketStatus, and an optional live WebSocket tick.
 *
 * Null semantics match MarketView's pre-refactor `deriveStockQuote`:
 * - After-hours (`post`) requires `regularClose` for `mainPrice`; never falls back to `prevClose` or `row.price`.
 * - Pre-market (`pre`) requires `prevClose` for `mainPrice`, and `regularTradingChange` / `regularTradingChangePercent`
 *   for `mainChange` / `mainChangePct`; never cross-fills from `row.change` / `row.changePercent`.
 * - A live tick is identified strictly by `liveTick.timestamp` or write-through `live_tick_at` / `liveTickAt`.
 */
export function deriveQuoteDisplay(
  row: QuoteDisplayInput | null | undefined,
  marketStatus?: MarketStatusInput,
  liveTick?: LiveTickInput | null,
): QuoteDisplayResult {
  const effectiveStatus: MarketStatusInput =
    marketStatus !== undefined
      ? marketStatus
      : row?.extType === 'pre'
        ? { market: 'extended-hours', afterHours: false, earlyHours: true }
        : row?.extType === 'post'
          ? { market: 'extended-hours', afterHours: true, earlyHours: false }
          : row?.extType === 'overnight'
            ? { market: 'extended-hours', overnight: true, afterHours: false, earlyHours: false }
            : null;

  const isUs = isUSEquity(row?.symbol);
  const rowPrice = row?.price ?? null;
  const rowChange = row?.change ?? null;
  const rowChangePct = row?.changePercent ?? row?.change_percent ?? null;

  // Only recognize explicit liveTick.timestamp or write-through live_tick_at / liveTickAt.
  const explicitTickTs =
    liveTick != null
      ? (liveTick.timestamp ?? liveTick.liveTickAt ?? liveTick.live_tick_at ?? null)
      : null;
  const tickHasTimestamp = explicitTickTs != null;
  const rowLastMinuteClose = row?.lastMinuteClose ?? row?.last_minute_close ?? null;
  const rowLiveTickAt = row?.liveTickAt ?? row?.live_tick_at ?? null;
  const rowHasLiveTick = row != null && rowLiveTickAt != null;
  const tickTs = tickHasTimestamp ? explicitTickTs : rowHasLiveTick ? rowLiveTickAt : null;
  const rawTickPrice = tickHasTimestamp
    ? liveTick?.price
    : rowHasLiveTick
      ? (liveTick?.price ??
          (rowLastMinuteClose != null
            ? rowLastMinuteClose
            : row?.lastMinuteClose === null || row?.last_minute_close === null
              ? null
              : rowPrice))
      : null;
  const tickPrice =
    typeof rawTickPrice === 'number' && Number.isFinite(rawTickPrice) ? rawTickPrice : null;

  if (isUs && isOvernightSession(effectiveStatus, row?.symbol)) {
    const fields = toExtendedSessionFields(row);
    const overnightLivePrice = resolveOvernightLivePrice(tickPrice, tickTs);
    const split = splitSession(fields, 'overnight', {
      livePrice: overnightLivePrice,
      previousClose: row?.fallbackPreviousClose ?? null,
      dayChange: { change: rowChange, pct: rowChangePct },
    });
    if (split.ext && split.headline) {
      return {
        session: split.ext.type,
        mainPrice: split.headline.price,
        mainChange: split.headline.change,
        mainChangePct: split.headline.pct,
        extPrice: split.ext.price,
        extChange: split.ext.change,
        extChangePct: split.ext.pct,
        extAnchor: split.headline.price,
      };
    }
    return {
      session: 'regular',
      mainPrice: split.headline ? split.headline.price : rowPrice,
      mainChange: split.headline ? split.headline.change : rowChange,
      mainChangePct: split.headline ? split.headline.pct : rowChangePct,
      extPrice: null,
      extChange: null,
      extChangePct: null,
      extAnchor: null,
    };
  }

  const info = isUs ? getExtendedHoursInfo(effectiveStatus ?? null, row ?? null) : null;
  const extType = isUs ? ((row?.extType !== undefined ? row.extType : info?.extType) ?? null) : null;
  const isUnprintedPreMarket =
    row != null && isUs && effectiveStatus?.earlyHours === true && extType == null;
  const session: 'regular' | ExtendedHoursType =
    extType ?? (isUnprintedPreMarket ? 'pre' : 'regular');

  if (session === 'regular') {
    const mainPrice =
      tickHasTimestamp && liveTick?.price != null
        ? liveTick.price
        : (liveTick?.price ?? rowPrice);
    const mainChange =
      tickHasTimestamp && liveTick?.change !== undefined
        ? (liveTick.change ?? null)
        : (liveTick?.change ?? rowChange);
    const livePct = liveTick?.changePercent ?? liveTick?.change_percent;
    const mainChangePct =
      tickHasTimestamp && livePct !== undefined
        ? (livePct ?? null)
        : (livePct ?? rowChangePct);
    return {
      session: 'regular',
      mainPrice,
      mainChange,
      mainChangePct,
      extPrice: null,
      extChange: null,
      extChangePct: null,
      extAnchor: null,
    };
  }

  const prevClose = info?.prevClose ?? row?.fallbackPreviousClose ?? null;
  const regularClose = info?.regularClose ?? null;
  const explicitRegularClose = row?.regularClose ?? row?.regular_close ?? null;
  const regChangeField = row?.regularTradingChange ?? row?.regular_trading_change ?? null;
  const regChangePctField =
    row?.regularTradingChangePercent ?? row?.regular_trading_change_percent ?? null;
  const isRegularOnlySnapshot = row?.regularOnly === true || row?.regular_only === true;

  // In pre-market with current-session prints (`extType === 'pre'`), a rolled row
  // holds yesterday's close in `prevClose`, while an unrolled row (e.g. Yahoo #1013)
  // holds yesterday's close in `regular_close` and the prior session in `previous_close`.
  // When pre-market has no prints yet (`isUnprintedPreMarket`), core-install Yahoo/FMP
  // fallback rows and prior-session AH rows also hold yesterday's close in `regular_close` / `price`.
  const isUnrolledPre =
    session === 'pre' &&
    explicitRegularClose != null &&
    (regChangeField != null || isRegularOnlySnapshot || prevClose == null);
  const settledClose =
    session === 'post'
      ? regularClose
      : isUnrolledPre
        ? explicitRegularClose
        : isUnprintedPreMarket
          ? (explicitRegularClose ?? (isRegularOnlySnapshot ? rowPrice : null) ?? prevClose)
          : (prevClose ?? explicitRegularClose);

  const unprintedRegularFallbackChange =
    isUnprintedPreMarket && isRegularOnlySnapshot
      ? (rowChange ?? (settledClose != null && prevClose != null ? settledClose - prevClose : null))
      : null;

  const mainChange =
    session === 'post' && regularClose != null && prevClose != null
      ? regularClose - prevClose
      : session === 'pre'
        ? (regChangeField ?? unprintedRegularFallbackChange)
        : null;

  const prePriorClose =
    session === 'pre' && settledClose != null && mainChange != null
      ? settledClose - mainChange
      : null;

  const mainChangePct =
    session === 'post'
      ? (mainChange != null && prevClose ? (mainChange / prevClose) * 100 : null)
      : session === 'pre'
        ? (regChangePctField ??
            (isUnprintedPreMarket && isRegularOnlySnapshot ? rowChangePct : null) ??
            (mainChange != null && prePriorClose ? (mainChange / prePriorClose) * 100 : null))
        : null;

  // In after-hours (`post`), require `regularClose` as the session anchor; do not accept
  // a post-market price synthesized against `prevClose` when `regularClose` is missing.
  // In pre-market without current-session prints (`extType == null`), suppress the
  // extended-hours sub-row so stale prior-session WS ticks never render as PM.
  const hasExtSessionTrade = extType != null && (session !== 'post' || regularClose != null);
  const extAnchor = hasExtSessionTrade ? (info?.extAnchor ?? null) : null;
  const baseExtPrice = hasExtSessionTrade ? (row?.extPrice ?? info?.extPrice ?? null) : null;
  const baseExtChange = hasExtSessionTrade ? (row?.extChange ?? info?.extChange ?? null) : null;
  const baseExtPct = hasExtSessionTrade ? (row?.extPct ?? info?.extPct ?? null) : null;

  const extPrice = hasExtSessionTrade ? (tickPrice ?? baseExtPrice) : null;
  const extChange = hasExtSessionTrade
    ? (tickPrice != null && extAnchor != null ? tickPrice - extAnchor : baseExtChange)
    : null;
  const extChangePct = hasExtSessionTrade
    ? (tickPrice != null && extAnchor ? ((tickPrice - extAnchor) / extAnchor) * 100 : baseExtPct)
    : null;

  return {
    session,
    mainPrice: settledClose,
    mainChange,
    mainChangePct,
    extPrice,
    extChange,
    extChangePct,
    extAnchor,
  };
}

export interface SerializedQuoteRow {
  symbol: string;
  price?: number;
  change?: number;
  changePercent?: number;
  session?: 'regular' | 'pre' | 'post' | 'overnight';
  preMarket?: number;
  preMarketChange?: number;
  preMarketChangePercent?: number;
  postMarket?: number;
  postMarketChange?: number;
  postMarketChangePercent?: number;
  overnight?: number;
  overnightChange?: number;
  overnightChangePercent?: number;
  currency?: string | null;
}

/** Build the serialized agent-facing quote row from a `deriveQuoteDisplay` result. */
export function buildSerializedQuoteRow(
  symbol: string,
  currency: string | null,
  d: QuoteDisplayResult,
): SerializedQuoteRow {
  const mainPrice = d.mainPrice != null ? roundQuote2(d.mainPrice) : undefined;
  const mainChange = d.mainChange != null ? roundQuote2(d.mainChange) : undefined;
  const mainChangePct = d.mainChangePct != null ? roundQuote2(d.mainChangePct) : undefined;

  if (d.session === 'regular') {
    return { symbol, price: mainPrice, change: mainChange, changePercent: mainChangePct, currency };
  }

  const extPrice = d.extPrice != null ? roundQuote2(d.extPrice) : undefined;
  const extChange = d.extChange != null ? roundQuote2(d.extChange) : undefined;
  const extChangePct = d.extChangePct != null ? roundQuote2(d.extChangePct) : undefined;

  if (d.session === 'post') {
    return {
      symbol,
      session: 'post',
      price: mainPrice,
      change: mainChange,
      changePercent: mainChangePct,
      postMarket: extPrice,
      postMarketChange: extChange,
      postMarketChangePercent: extChangePct,
      currency,
    };
  }
  if (d.session === 'overnight') {
    return {
      symbol,
      session: 'overnight',
      price: mainPrice,
      change: mainChange,
      changePercent: mainChangePct,
      overnight: extPrice,
      overnightChange: extChange,
      overnightChangePercent: extChangePct,
      currency,
    };
  }
  return {
    symbol,
    session: 'pre',
    price: mainPrice,
    change: mainChange,
    changePercent: mainChangePct,
    preMarket: extPrice,
    preMarketChange: extChange,
    preMarketChangePercent: extChangePct,
    currency,
  };
}

/** Format an extended-hours markdown line (`<label> <amount> <delta> (<pct> <basis>)`). */
export function formatExtendedMoveLine(
  label: string,
  amountText: string,
  change: number | undefined,
  changePercent: number | undefined,
  basis: string,
  formatDelta?: (n: number) => string,
): string {
  const bits = [`${label} ${amountText}`];
  if (change !== undefined && changePercent !== undefined) {
    const delta = formatDelta
      ? formatDelta(change)
      : (() => {
          const rounded = roundQuote2(change);
          return `${rounded >= 0 ? '+' : ''}${rounded.toFixed(2)}`;
        })();
    bits.push(`${delta} (${formatSignedPct2(changePercent)} ${basis})`);
  } else if (changePercent !== undefined) {
    bits.push(`(${formatSignedPct2(changePercent)} ${basis})`);
  }
  return bits.join(' ');
}

// Company-page headline and extended row for the overnight session, kept out of the upstream
// useStockQuoteModel hook; only a tick printed overnight stands in for the extended price.
type Tone = 'positive' | 'negative' | '';

function overnightTone(n: number | null | undefined): Tone {
  if (n == null || n === 0) return '';
  return n > 0 ? 'positive' : 'negative';
}

export interface OvernightCompanyQuote {
  headline: SplitFigures & { tone: Tone };
  ext: (NonNullable<SessionSplit['ext']> & {
    label: string;
    settledClose: number;
    settledChange: number | null;
    settledChangePct: number | null;
    settledTone: Tone;
  }) | null;
}

/**
 * The overnight split for the company header. Returns null when the snapshot gives no settled
 * close to anchor on, so the caller keeps its own figures.
 */
export function deriveOvernightCompanyQuote({
  snapshot,
  previousClose,
  tickPrice,
  tickAt,
}: {
  snapshot: SnapshotData | null;
  previousClose: number | null;
  tickPrice: number | null | undefined;
  tickAt: number | null | undefined;
}): OvernightCompanyQuote | null {
  const { headline: split, ext: sessionExt } = splitSession(
    snapshot ? sessionFields(snapshot) : null,
    'overnight',
    { previousClose, livePrice: resolveOvernightLivePrice(tickPrice, tickAt) },
  );
  if (!split) return null;
  const splitTone = overnightTone(split.change);
  const headline = { ...split, tone: splitTone };
  if (!sessionExt) return { headline, ext: null };
  return {
    headline,
    ext: {
      ...sessionExt,
      label: SESSION_LABEL[sessionExt.type].long,
      settledClose: split.price,
      settledChange: split.change,
      settledChangePct: split.pct,
      settledTone: splitTone,
    },
  };
}
