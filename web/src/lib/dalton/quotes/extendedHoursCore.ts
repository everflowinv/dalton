// DALTON-HOOK(extended-hours-quotes): Pure extended-hours calculation shared by marketUtils and deriveQuoteDisplay without @/api/client.
import { effectivePhase, type ExtendedHoursType } from '@/lib/bars/marketSession';
import { sessionFields } from '@/lib/quotes/quoteAdapters';
import { splitSession } from '@/packs/finance/quotes/sessionSplit';
import type { ExtendedSessionFields } from '@/types/market';

export interface MarketStatusData {
  market?: string;
  afterHours?: boolean;
  earlyHours?: boolean;
  overnight?: boolean;
  [key: string]: unknown;
}

export const SESSION_LABEL: Record<ExtendedHoursType, { long: string; short: string }> = {
  pre: { long: 'Pre-Market', short: 'PM' },
  post: { long: 'After-Hours', short: 'AH' },
  overnight: { long: 'Overnight', short: 'ON' },
};

export function isOvernightSession(
  status: MarketStatusData | null | undefined,
  symbol: string | null | undefined,
): boolean {
  return Boolean(status?.market && status.overnight) && effectivePhase('overnight', symbol) === 'overnight';
}

export interface ExtendedHoursRow {
  symbol?: string | null;
  price?: number | null;
  session?: ExtendedSessionFields | null;
  earlyTradingChangePercent?: number | null;
  lateTradingChangePercent?: number | null;
  early_trading_change_percent?: number | null;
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
  earlyTradingChange?: number | null;
  early_trading_change?: number | null;
  lateTradingChange?: number | null;
  late_trading_change?: number | null;
  regularClose?: number | null;
  regular_close?: number | null;
  regularOnly?: boolean | null;
  regular_only?: boolean | null;
  regularTradingChange?: number | null;
  regular_trading_change?: number | null;
  regularTradingChangePercent?: number | null;
  regular_trading_change_percent?: number | null;
  previousClose?: number | null;
  previous_close?: number | null;
}

export interface ExtendedHoursInfo {
  extPct: number | null;
  extLabel: string | null;
  extType: ExtendedHoursType | null;
  extPrice: number | null;
  extChange: number | null;
  /** The close the extended move is measured against: regular close for post, prev close (or unrolled regular close) for pre/overnight. */
  extAnchor: number | null;
  prevClose: number | null;
  /** Official regular-session close (prevClose + regular_trading_change); null when the row lacks it. */
  regularClose: number | null;
}

/**
 * Normalize a camelCase or snake_case quote row (or one already carrying `session`)
 * into upstream `ExtendedSessionFields` via `sessionFields`.
 */
export function toExtendedSessionFields(
  data: ExtendedHoursRow | null | undefined,
): ExtendedSessionFields | null {
  if (!data) return null;
  const s = data.session ?? null;
  const raw = sessionFields(data as Record<string, unknown>);
  return {
    price: s ? (s.price ?? null) : (raw.price ?? data.price ?? null),
    previousClose: s?.previousClose ?? raw.previousClose ?? data.previousClose ?? null,
    regularClose: s?.regularClose ?? raw.regularClose ?? data.regularClose ?? null,
    regularTradingChange:
      s?.regularTradingChange ?? raw.regularTradingChange ?? data.regularTradingChange ?? null,
    regularTradingChangePercent:
      s?.regularTradingChangePercent ??
      raw.regularTradingChangePercent ??
      data.regularTradingChangePercent ??
      null,
    lastMinuteClose: s?.lastMinuteClose ?? raw.lastMinuteClose ?? data.lastMinuteClose ?? null,
    earlyTradingChange:
      s?.earlyTradingChange ?? raw.earlyTradingChange ?? data.earlyTradingChange ?? null,
    lateTradingChange:
      s?.lateTradingChange ?? raw.lateTradingChange ?? data.lateTradingChange ?? null,
    earlyTradingChangePercent:
      s?.earlyTradingChangePercent ??
      raw.earlyTradingChangePercent ??
      data.earlyTradingChangePercent ??
      null,
    lateTradingChangePercent:
      s?.lateTradingChangePercent ??
      raw.lateTradingChangePercent ??
      data.lateTradingChangePercent ??
      null,
    overnightTradingChange:
      s?.overnightTradingChange ??
      raw.overnightTradingChange ??
      data.overnightTradingChange ??
      null,
    overnightTradingChangePercent:
      s?.overnightTradingChangePercent ??
      raw.overnightTradingChangePercent ??
      data.overnightTradingChangePercent ??
      null,
    lastTradeAt: s?.lastTradeAt ?? raw.lastTradeAt ?? data.lastTradeAt ?? null,
    lastTradePrice: s?.lastTradePrice ?? raw.lastTradePrice ?? data.lastTradePrice ?? null,
    regularOnly: s?.regularOnly ?? raw.regularOnly ?? data.regularOnly ?? null,
  };
}

/**
 * Compute extended-hours display info from market status and a data row.
 * Accepts both camelCase (snapshot-enriched rows) and snake_case (raw snapshot) field names.
 */
export function getExtendedHoursInfo(
  marketStatus: MarketStatusData | null,
  data: ExtendedHoursRow | null,
  { shortLabels = false } = {},
): ExtendedHoursInfo {
  // Only use the snapshot/row's own previousClose (never fallbackPreviousClose) when synthesizing regularClose.
  const prevClose = data?.previousClose ?? data?.previous_close ?? null;
  const explicitRegularClose = data?.regularClose ?? data?.regular_close ?? null;
  // Prefer the provider-exact close; the change fields are served at reduced
  // precision (1dp), so deriving the close from them is off by cents.
  const regularChange = data?.regularTradingChange ?? data?.regular_trading_change ?? null;
  const regularClose =
    explicitRegularClose ??
    (prevClose != null && regularChange != null
      ? Math.round((prevClose + regularChange) * 100) / 100
      : null);

  if (isOvernightSession(marketStatus, data?.symbol)) {
    const split = splitSession(toExtendedSessionFields(data), 'overnight');
    if (!split.ext) {
      return {
        extPct: null,
        extLabel: null,
        extType: null,
        extPrice: null,
        extChange: null,
        extAnchor: split.headline?.price ?? prevClose,
        prevClose,
        regularClose,
      };
    }
    return {
      extPct: split.ext.pct,
      extLabel: shortLabels ? SESSION_LABEL[split.ext.type].short : SESSION_LABEL[split.ext.type].long,
      extType: split.ext.type,
      extPrice: split.ext.price,
      extChange: split.ext.change,
      extAnchor: split.headline?.price ?? prevClose,
      prevClose,
      regularClose,
    };
  }

  const isRegularOpen =
    marketStatus?.market === 'open' && !marketStatus?.afterHours && !marketStatus?.earlyHours;
  const isPreMarket = marketStatus?.earlyHours === true;

  const earlyPct = data?.earlyTradingChangePercent ?? data?.early_trading_change_percent ?? null;
  const latePct = data?.lateTradingChangePercent ?? data?.late_trading_change_percent ?? null;

  const extPct = isPreMarket
    ? earlyPct
    : !isRegularOpen && latePct != null
      ? latePct
      : null;

  const extType: ExtendedHoursType | null = isPreMarket
    ? earlyPct != null
      ? 'pre'
      : null
    : !isRegularOpen && latePct != null
      ? 'post'
      : null;

  const extLabel = extType
    ? shortLabels
      ? SESSION_LABEL[extType].short
      : SESSION_LABEL[extType].long
    : null;

  // The extended moves are declared against different closes: early
  // (pre-market) vs the previous daily close (or explicit regular_close on an
  // unrolled Yahoo #1013 row), late (after-hours) vs today's regular close.
  // Anchoring both on prevClose produced nonsense post prices.
  const isUnrolledPre =
    extType === 'pre' &&
    explicitRegularClose != null &&
    (regularChange != null || data?.regularOnly === true || data?.regular_only === true || prevClose == null);
  const extAnchor =
    extType === 'post' ? (regularClose ?? prevClose)
    : isUnrolledPre ? explicitRegularClose
    : prevClose;

  // Extended price precedence: minute-aggregate close (the consolidated last
  // sale — what the chart's bars show; the provider's last_trade and the
  // change fields derived from it can track an odd-lot print that doesn't
  // update the official last) → exact dollar change → rounded percent. When
  // the aggregate close is used, the whole triple is re-derived from it so
  // price/change/percent stay one coherent statement.
  const lastMinuteClose = data?.lastMinuteClose ?? data?.last_minute_close ?? null;
  const extDollar =
    extType === 'post'
      ? (data?.lateTradingChange ?? data?.late_trading_change ?? null)
      : extType === 'pre'
        ? (data?.earlyTradingChange ?? data?.early_trading_change ?? null)
        : null;
  let extPrice: number | null;
  let extChange: number | null;
  let displayPct = extPct;
  if (extType && lastMinuteClose != null && extAnchor != null) {
    extPrice = lastMinuteClose;
    extChange = Math.round((lastMinuteClose - extAnchor) * 100) / 100;
    displayPct = Math.round((extChange / extAnchor) * 10000) / 100;
  } else {
    extChange =
      extDollar ??
      (extPct != null && extAnchor != null
        ? Math.round(extAnchor * (extPct / 100) * 100) / 100
        : null);
    extPrice =
      extAnchor != null && extChange != null
        ? Math.round((extAnchor + extChange) * 100) / 100
        : null;
  }

  return {
    extPct: displayPct,
    extLabel,
    extType,
    extPrice,
    extChange,
    extAnchor,
    prevClose,
    regularClose,
  };
}
