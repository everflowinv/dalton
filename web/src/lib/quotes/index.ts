/**
 * Unified frontend quote layer. See quoteBatcher.ts for the coalescing design.
 */
export { quoteQueryOptions, useQuote, useQuotes } from './useQuotes';
export type { UseQuotesOptions } from './useQuotes';
export { quoteKey, stockKey } from './quoteBatcher';
export type { QuoteRow } from './quoteBatcher';
export { isOverdue, overdueSince } from './overdue';
export type { QuoteRefresh } from './overdue';
export { snapshotToStockPrice } from './quoteAdapters';
export { regularOnlyClose, writeQuoteFromWs } from './quoteWriteThrough';
// DALTON-HOOK(extended-hours-quotes): Export shared deriveQuoteDisplay helper, formatters, and types from dalton quotes dir.
export { deriveOvernightCompanyQuote, deriveQuoteDisplay, resolveOvernightLivePrice, roundQuote2, formatSignedPct2, SESSION_LABEL } from '@/lib/dalton/quotes/deriveQuoteDisplay';
export type { QuoteDisplayInput, LiveTickInput, QuoteDisplayResult, MarketStatusInput } from '@/lib/dalton/quotes/deriveQuoteDisplay';
