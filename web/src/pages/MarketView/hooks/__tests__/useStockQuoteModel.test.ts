import { describe, it, expect, vi } from 'vitest';
import type { TFunction } from 'i18next';
import { QueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import { writeQuoteFromWs } from '@/lib/quotes/quoteWriteThrough';
import type { SnapshotData } from '@/types/market';
import { getExtendedHoursInfo } from '@/lib/marketUtils';
import { quoteCurrency, quotePlaces } from '@/lib/bars';
import { resolveDualName } from '@/lib/displayName';
import { isLiveRow, resolveFreshnessBadge } from '@/lib/freshness';
import { isUSEquity } from '../../utils/chartConstants';
import type { PriceUpdate } from '../useMarketDataWS';
import { deriveStockQuote, quoteDotState, quoteSessionText, type ChangeTone, type QuoteStatus, type StockQuoteInputs, type StockQuoteModel } from '../useStockQuoteModel';

// DALTON-HOOK(extended-hours-quotes): Verbatim pre-refactor deriveStockQuote from .agy/legacy_useStockQuoteModel.ts (only function name changed).
function toneOf(n: number | null | undefined): ChangeTone {
  if (n == null || n === 0) return '';
  return n > 0 ? 'positive' : 'negative';
}

function legacyDeriveStockQuote({
  symbol, stockInfo, realTimePrice, quoteData, snapshot, marketStatus, wsStatus, wsHasData = false, marketPhase = null, displayOverride = null,
}: StockQuoteInputs): StockQuoteModel {
  const price = realTimePrice?.price ?? stockInfo?.Price ?? null;
  const change = realTimePrice?.change ?? null;
  const changePercent = realTimePrice?.changePercent ?? null;
  const tone = toneOf(change);
  const previousClose = snapshot?.previous_close ?? quoteData?.previousClose ?? null;

  // Extended hours (market convention): the big number is the last official
  // close — today's regular close after-hours, the previous close pre-market —
  // with a coherent change pair against the previous close; the extended move
  // renders on its own against its declared anchor. A live tick (has a
  // timestamp; quote rows don't) overrides the derived ext price.
  // DALTON-HOOK(extended-hours-quotes): Exact legacy extended-hours block from .agy/legacy_useStockQuoteModel.ts.
  const { extPct, extType, extPrice, extChange, extAnchor, regularClose } = getExtendedHoursInfo(marketStatus, snapshot);
  const tickAt = (realTimePrice as PriceUpdate | null)?.timestamp ?? null;
  const tickPrice = tickAt != null ? (realTimePrice?.price ?? null) : null;
  const extDisplayPrice = tickPrice ?? extPrice;
  const extDisplayChange = tickPrice != null && extAnchor != null ? tickPrice - extAnchor : extChange;
  const extDisplayPct = tickPrice != null && extAnchor ? ((tickPrice - extAnchor) / extAnchor) * 100 : extPct;
  const settledClose = (extType === 'post' ? regularClose : previousClose) ?? null;
  const settledChange = extType === 'post' && regularClose != null && previousClose != null ? regularClose - previousClose : null;
  const settledChangePct = settledChange != null && previousClose ? (settledChange / previousClose) * 100 : null;

  const ext = extType && settledClose != null && extDisplayPrice != null && extDisplayPct != null
    ? {
        type: extType,
        label: extType === 'pre' ? 'Pre-Market' : 'After-Hours',
        price: extDisplayPrice,
        change: extDisplayChange ?? null,
        pct: extDisplayPct,
        settledClose,
        settledChange,
        settledChangePct,
        settledTone: toneOf(settledChange),
      }
    : null;

  const headline = ext
    ? { price: ext.settledClose, change: ext.settledChange, pct: ext.settledChangePct, tone: ext.settledTone }
    : { price, change, pct: changePercent, tone };

  const isLive = wsStatus === 'connected' && isUSEquity(symbol) && wsHasData;
  const status: QuoteStatus = marketPhase === 'closed' ? 'closed' : isLive ? 'live' : 'delayed';
  const providers = (marketStatus?.providers ?? []) as string[];
  const activeSource = isLive ? 'ginlix-data' : (snapshot?.source ?? null);
  const dataSources = activeSource ? [activeSource] : providers;

  const averageVolume = quoteData?.avgVolume ?? stockInfo?.AverageVolume ?? null;
  const volume = stockInfo?.Volume ?? null;

  const nameSource = displayOverride ?? { name: stockInfo?.Name, nameLocal: stockInfo?.NameLocal, nameEn: stockInfo?.NameEn };
  const { primary: displayName, secondary: displaySecondaryName, named: hasName } = resolveDualName(nameSource, symbol);
  const quoteFreshness = snapshot?.freshness ?? null;
  const quoteFields = { tier: snapshot?.tier, freshness: quoteFreshness };

  return {
    price,
    change,
    changePercent,
    tone,
    headline,
    places: quotePlaces(symbol, { currency: snapshot?.currency, assetClass: snapshot?.asset_class, price: previousClose ?? price }),
    status,
    phase: marketPhase,
    tickAt,
    previousClose,
    open: realTimePrice?.open ?? stockInfo?.Open ?? null,
    high: realTimePrice?.high ?? stockInfo?.High ?? null,
    low: realTimePrice?.low ?? stockInfo?.Low ?? null,
    fiftyTwoWeekHigh: quoteData?.yearHigh ?? stockInfo?.['52WeekHigh'] ?? null,
    fiftyTwoWeekLow: quoteData?.yearLow ?? stockInfo?.['52WeekLow'] ?? null,
    averageVolume,
    volume,
    shownVolume: volume ?? averageVolume,
    volumeIsAverage: volume == null && averageVolume != null,
    displayName,
    displaySecondaryName,
    hasName,
    displayExchange: displayOverride?.exchange ?? stockInfo?.Exchange ?? '',
    dataSources,
    currency: quoteCurrency(snapshot?.currency, symbol, snapshot?.asset_class),
    quoteBadge: resolveFreshnessBadge(quoteFields),
    quoteIsFresh: isLiveRow(quoteFields),
    asOf: snapshot?.as_of ?? quoteFreshness?.actual_latest ?? null,
    ext,
  };
}

const base: StockQuoteInputs = {
  symbol: 'AMD',
  stockInfo: null,
  realTimePrice: null,
  quoteData: null,
  snapshot: null,
  marketStatus: { providers: [] },
  wsStatus: 'disconnected',
};

const row = { symbol: 'AMD', price: 101.23, open: 100, high: 102, low: 99, change: 1.23, changePercent: 1.23, volume: 0, previousClose: 100 };

describe('deriveStockQuote', () => {
  it('keeps a missing change pair null rather than zero', () => {
    const q = deriveStockQuote({ ...base, stockInfo: { Symbol: 'AMD', Name: 'AMD', Price: 101.23 } as never });
    expect(q.price).toBe(101.23);
    expect(q.change).toBeNull();
    expect(q.changePercent).toBeNull();
    expect(q.tone).toBe('');
    expect(q.headline).toEqual({ price: 101.23, change: null, pct: null, tone: '' });
  });

  it('headlines the row price in a regular session', () => {
    const q = deriveStockQuote({
      ...base,
      marketStatus: { market: 'open', afterHours: false, earlyHours: false, providers: [] },
      realTimePrice: row,
    });
    expect(q.ext).toBeNull();
    expect(q.headline).toEqual({ price: 101.23, change: 1.23, pct: 1.23, tone: 'positive' });
  });

  // DALTON-HOOK(extended-hours-quotes): outer price/change/tone stay on regular close in pre-market; pre-market trade stays in ext.
  it('keeps outer price on regular close while preserving the early trade in ext', () => {
    const q = deriveStockQuote({
      ...base,
      marketStatus: { market: 'extended-hours', earlyHours: true },
      snapshot: { symbol: 'AMD', price: 95, previous_close: 100, regular_close: 95, regular_trading_change: -5,
        early_trading_change: 1.9, early_trading_change_percent: 2 },
      realTimePrice: { ...row, price: 95, change: -5, changePercent: -5 },
    });
    expect(q.headline).toMatchObject({ price: 95, pct: -5, tone: 'negative' });
    expect(q.price).toBe(95);
    expect(q.change).toBe(-5);
    expect(q.changePercent).toBe(-5);
    expect(q.tone).toBe('negative');
    expect(q.ext).toMatchObject({ type: 'pre', price: 96.9, change: 1.9, pct: 2 });
  });

  it('headlines the settled close after hours and keeps the session move in ext', () => {
    const q = deriveStockQuote({
      ...base,
      marketStatus: { market: 'closed', afterHours: false, earlyHours: false, providers: [] },
      snapshot: { symbol: 'AMD', price: 96.5, previous_close: 100, regular_trading_change: -4, late_trading_change_percent: -1, source: 'x' },
      realTimePrice: { ...row, price: 96.5, change: -3.5, changePercent: -3.5 },
    });
    expect(q.ext?.type).toBe('post');
    expect(q.headline.price).toBe(96);
    expect(q.headline.change).toBe(-4);
    expect(q.headline.pct).toBe(-4);
    expect(q.headline.tone).toBe('negative');
  });

  // DALTON-HOOK(extended-hours-quotes): Lock pre-market settled change and after-hours invariance in deriveStockQuote.
  it('headlines previous close and prior session regular change in pre-market for GOOG', () => {
    const preQ = deriveStockQuote({
      ...base,
      symbol: 'GOOG',
      marketStatus: { market: 'extended-hours', afterHours: false, earlyHours: true, providers: [] },
      snapshot: {
        symbol: 'GOOG',
        price: 320.76,
        previous_close: 320.76,
        regular_close: 320.76,
        regular_trading_change: -3.46,
        regular_trading_change_percent: -1.0672,
        early_trading_change: 1.5,
        early_trading_change_percent: 0.4676,
        market_status: 'early_trading',
      },
      realTimePrice: { ...row, symbol: 'GOOG', price: 320.76, change: 1.5, changePercent: 0.47, previousClose: 320.76 },
    });
    expect(preQ.ext?.type).toBe('pre');
    expect(preQ.headline.price).toBe(320.76);
    expect(preQ.headline.change).toBe(-3.46);
    expect(preQ.headline.pct).toBeCloseTo(-1.0672, 4);
    expect(preQ.headline.tone).toBe('negative');
    expect(preQ.ext?.price).toBe(322.26);
    expect(preQ.ext?.pct).toBeCloseTo(0.4676, 4);
    expect(preQ.price).toBe(320.76);

    // DALTON-HOOK(extended-hours-quotes): Verify after-hours GOOG derivation remains unchanged.
    const postQ = deriveStockQuote({
      ...base,
      symbol: 'GOOG',
      marketStatus: { market: 'extended-hours', afterHours: true, earlyHours: false, providers: [] },
      snapshot: {
        symbol: 'GOOG',
        price: 317.28,
        regular_close: 317.28,
        previous_close: 320.76,
        regular_trading_change: -3.48,
        late_trading_change_percent: 0.2584,
        market_status: 'late_trading',
      },
      realTimePrice: { ...row, symbol: 'GOOG', price: 317.28, change: -2.66, changePercent: -0.83, previousClose: 320.76 },
    });
    expect(postQ.ext?.type).toBe('post');
    expect(postQ.headline.price).toBe(317.28);
    expect(postQ.headline.change).toBeCloseTo(-3.48, 2);
    expect(postQ.headline.pct).toBeCloseTo(-1.0849, 3);
    expect(postQ.headline.tone).toBe('negative');
    expect(postQ.ext?.price).toBe(318.1);
    expect(postQ.ext?.pct).toBeCloseTo(0.2584, 4);
  });

  it('status: a closed phase wins over a live feed, a live feed reads live, anything else delayed', () => {
    expect(deriveStockQuote({ ...base, wsStatus: 'connected', wsHasData: true, marketPhase: 'closed' }).status).toBe('closed');
    expect(deriveStockQuote({ ...base, wsStatus: 'connected', wsHasData: true, marketPhase: 'post' }).status).toBe('live');
    expect(deriveStockQuote({ ...base, marketPhase: 'closed' }).status).toBe('closed');
    expect(deriveStockQuote({ ...base, marketPhase: 'post' }).status).toBe('delayed');
    expect(deriveStockQuote({ ...base }).status).toBe('delayed');
    // Only a US equity can be live off the WS feed.
    expect(deriveStockQuote({ ...base, symbol: '0700.HK', wsStatus: 'connected', wsHasData: true }).status).toBe('delayed');
  });

  it('overnight: headlines the previous close and keeps the overnight move in ext', () => {
    const q = deriveStockQuote({
      ...base,
      marketStatus: { market: 'extended-hours', overnight: true, providers: [] },
      marketPhase: 'overnight',
      snapshot: { symbol: 'AMD', price: 102, previous_close: 100, overnight_trading_change: 2, overnight_trading_change_percent: 2, last_minute_close: 102, source: 'x' },
      realTimePrice: { ...row, price: 102, change: 2, changePercent: 2 },
    });
    expect(q.ext).toMatchObject({ type: 'overnight', label: 'Overnight', price: 102, change: 2 });
    expect(q.headline).toEqual({ price: 100, change: null, pct: null, tone: '' });
    expect(q.status).toBe('delayed');
    expect(q.phase).toBe('overnight');
  });

  it('overnight: a regular-only row keeps its close as the headline once a tick replaces its price', () => {
    // A source that stops at the regular close prices the row at it (105);
    // the night's first tick (106) is written through into the same row.
    vi.useFakeTimers();
    try {
      const tickTime = Date.parse('2026-12-07T21:05:00-05:00');
      vi.setSystemTime(new Date(tickTime));
      const qc = new QueryClient();
      const key = queryKeys.quote.detail('AMD');
      qc.setQueryData(key, { symbol: 'AMD', price: 105, previous_close: 100, change: 5, change_percent: 5, regular_only: true, source: 'fmp' });
      writeQuoteFromWs(qc, 'AMD', { price: 106, change: 1, changePercent: 100 / 105, extended: true });
      const q = deriveStockQuote({
        ...base,
        marketStatus: { market: 'extended-hours', overnight: true, providers: [] },
        marketPhase: 'overnight',
        snapshot: qc.getQueryData<SnapshotData>(key)!,
        realTimePrice: { ...row, price: 106, change: 1, changePercent: 100 / 105, timestamp: tickTime },
      });
      expect(q.headline).toMatchObject({ price: 105, change: 5 });
      expect(q.ext).toMatchObject({ type: 'overnight', price: 106, change: 1 });
    } finally {
      vi.useRealTimers();
    }
  });

  // DALTON-HOOK(extended-hours-quotes): Reject stale after-hours ticks in the company page overnight branch using the shared overnight-print validator.
  it('overnight: ignores a cached 19:58 ET after-hours tick (104) at 22:00 ET and keeps REST overnight 106 (+0.95%)', () => {
    vi.useFakeTimers();
    try {
      const T_ah_1958 = Date.parse('2026-12-07T19:58:00-05:00');
      const T_on_2200 = Date.parse('2026-12-07T22:00:00-05:00');
      vi.setSystemTime(new Date(T_on_2200));
      const q = deriveStockQuote({
        ...base,
        marketStatus: { market: 'extended-hours', overnight: true, afterHours: false, earlyHours: false, providers: [] },
        marketPhase: 'overnight',
        snapshot: {
          symbol: 'AMD',
          price: 106,
          previous_close: 105,
          overnight_trading_change: 1,
          overnight_trading_change_percent: 100 / 105,
          source: 'langalpha-data',
        },
        realTimePrice: {
          ...row,
          price: 104,
          change: -1,
          changePercent: -100 / 105,
          previousClose: 105,
          timestamp: T_ah_1958,
        },
      });
      expect(q.phase).toBe('overnight');
      expect(q.headline).toEqual({ price: 105, change: null, pct: null, tone: '' });
      expect(q.ext).toMatchObject({ type: 'overnight', label: 'Overnight' });
      expect(q.ext?.price).toBeCloseTo(106, 4);
      expect(q.ext?.change).toBeCloseTo(1, 4);
      expect(q.ext?.pct).toBeCloseTo(100 / 105, 4);
      expect(Math.round((q.ext?.pct ?? 0) * 100) / 100).toBe(0.95);
    } finally {
      vi.useRealTimers();
    }
  });

  it('overnight: an index, which never trades then, reads closed', () => {
    const q = deriveStockQuote({ ...base, symbol: '^GSPC', marketPhase: 'overnight' });
    expect(q.status).toBe('closed');
    expect(q.phase).toBe('closed');
  });

  // DALTON-HOOK(extended-hours-quotes): Resolve effective phase once from marketStatus so header session text and quote split always agree during session transitions.
  it('overnight: resolves phase once from marketStatus so status label and quote split stay consistent when chart marketPhase differs', () => {
    const t = ((key: string) => key) as unknown as TFunction;

    const qOvernightStatusOnly = deriveStockQuote({
      ...base,
      marketStatus: { market: 'extended-hours', overnight: true, providers: [] },
      marketPhase: null,
      snapshot: { symbol: 'AMD', price: 102, previous_close: 100, overnight_trading_change: 2, overnight_trading_change_percent: 2, source: 'x' },
      realTimePrice: { ...row, price: 102, change: 2, changePercent: 2 },
    });
    expect(qOvernightStatusOnly.phase).toBe('overnight');
    expect(quoteSessionText(t, qOvernightStatusOnly)).toBe('marketView:quote.overnight');
    expect(qOvernightStatusOnly.ext).toMatchObject({ type: 'overnight', label: 'Overnight', price: 102, change: 2 });
    expect(qOvernightStatusOnly.headline).toEqual({ price: 100, change: null, pct: null, tone: '' });

    // Chart switched to overnight while marketStatus still says afterHours: BOTH status label and quote split stay on after-hours consistently.
    const qChartAhead = deriveStockQuote({
      ...base,
      marketStatus: { market: 'extended-hours', afterHours: true, earlyHours: false, providers: [] },
      marketPhase: 'overnight',
      snapshot: {
        symbol: 'AMD',
        price: 105,
        regular_close: 105,
        previous_close: 100,
        regular_trading_change: 5,
        late_trading_change: 1,
        late_trading_change_percent: 100 / 105,
        market_status: 'late_trading',
      },
      realTimePrice: { ...row, price: 105, change: 5, changePercent: 5 },
    });
    expect(qChartAhead.phase).toBe('post');
    expect(quoteSessionText(t, qChartAhead)).toBe('marketView:quote.afterHours');
    expect(qChartAhead.ext).toMatchObject({ type: 'post', label: 'After-Hours', price: 106 });

    // Reverse: marketStatus switched to overnight while chart still says post and snapshot only has post-market data: header says overnight and no stale After-Hours row is rendered.
    const qStatusAhead = deriveStockQuote({
      ...base,
      marketStatus: { market: 'extended-hours', overnight: true, afterHours: false, earlyHours: false, providers: [] },
      marketPhase: 'post',
      snapshot: {
        symbol: 'AMD',
        price: 105,
        regular_close: 105,
        previous_close: 100,
        regular_trading_change: 5,
        late_trading_change: 1,
        late_trading_change_percent: 100 / 105,
        market_status: 'late_trading',
      },
      realTimePrice: { ...row, price: 105, change: 5, changePercent: 5 },
    });
    expect(qStatusAhead.phase).toBe('overnight');
    expect(quoteSessionText(t, qStatusAhead)).toBe('marketView:quote.overnight');
    expect(qStatusAhead.ext).toBeNull();
  });

  it('carries the live tick time only when the row is a tick', () => {
    expect(deriveStockQuote({ ...base, realTimePrice: row }).tickAt).toBeNull();
    expect(deriveStockQuote({ ...base, realTimePrice: { ...row, timestamp: 1700000000000 } }).tickAt).toBe(1700000000000);
  });

  // DALTON-HOOK(extended-hours-quotes): Assert field-for-field parity against verbatim legacyDeriveStockQuote across all edge cases (with and without quoteData).
  it('matches legacy pre-refactor deriveStockQuote field-for-field across missing fields, sub-cent prices, negative half-way values, and quoteData fallback', () => {
    const preStatus = { market: 'extended-hours', afterHours: false, earlyHours: true, providers: [] };
    const postStatus = { market: 'extended-hours', afterHours: true, earlyHours: false, providers: [] };
    const openStatus = { market: 'open', afterHours: false, earlyHours: false, providers: [] };

    const baseCases: StockQuoteInputs[] = [
      // 1. Pre-market missing regular_trading_change and regular_trading_change_percent -> settledChange: null, settledChangePct: null
      {
        ...base,
        symbol: 'GOOG',
        marketStatus: preStatus,
        snapshot: {
          symbol: 'GOOG',
          price: 322.26,
          previous_close: 320.76,
          change: 1.5,
          change_percent: 0.4676,
          early_trading_change: 1.5,
          early_trading_change_percent: 0.4676,
        },
        realTimePrice: { ...row, symbol: 'GOOG', price: 322.26, change: 1.5, changePercent: 0.4676, previousClose: 320.76 },
      },
      // 2. Pre-market with regular_trading_change present (the ONLY intentional difference from legacy: prior-session change shown in headline/ext)
      {
        ...base,
        symbol: 'GOOG',
        marketStatus: preStatus,
        snapshot: {
          symbol: 'GOOG',
          price: 322.26,
          previous_close: 320.76,
          regular_trading_change: -3.46,
          early_trading_change: 1.5,
          early_trading_change_percent: 0.4676,
        },
        realTimePrice: { ...row, symbol: 'GOOG', price: 322.26, change: 1.5, changePercent: 0.4676, previousClose: 320.76 },
      },
      // 3. After-hours missing regular_close AND regular_trading_change -> settledClose is null, so ext is null
      {
        ...base,
        symbol: 'GOOG',
        marketStatus: postStatus,
        snapshot: {
          symbol: 'GOOG',
          price: 318.1,
          previous_close: 320.76,
          change: -2.66,
          change_percent: -0.83,
          late_trading_change_percent: 0.2584,
        },
        realTimePrice: { ...row, symbol: 'GOOG', price: 318.1, change: -2.66, changePercent: -0.83, previousClose: 320.76 },
      },
      // 4. Sub-cent prices in after-hours without live tick (legacy uses getExtendedHoursInfo extChange = 0.01)
      {
        ...base,
        symbol: 'PENNY',
        marketStatus: postStatus,
        snapshot: {
          symbol: 'PENNY',
          price: 0.5123,
          regular_close: 0.5045,
          previous_close: 0.5012,
          last_minute_close: 0.5123,
          late_trading_change_percent: 1.5461,
        },
        realTimePrice: { ...row, symbol: 'PENNY', price: 0.5123, change: 0.0111, changePercent: 2.2147, previousClose: 0.5012 },
      },
      // 5. Negative half-way values (-0.125 and -0.125%) with live tick
      {
        ...base,
        symbol: 'HALF',
        marketStatus: postStatus,
        snapshot: {
          symbol: 'HALF',
          price: 99.875,
          regular_close: 99.875,
          previous_close: 100,
          regular_trading_change: -0.125,
          regular_trading_change_percent: -0.125,
          late_trading_change: -0.125,
          late_trading_change_percent: -0.125,
        },
        realTimePrice: { ...row, symbol: 'HALF', price: 99.75015625, change: -0.24984375, changePercent: -0.25, timestamp: 1700000003000 },
      },
      // 6. Regular session with live tick
      {
        ...base,
        symbol: 'GOOG',
        marketStatus: openStatus,
        snapshot: { symbol: 'GOOG', price: 317.28, previous_close: 320.76 },
        realTimePrice: { ...row, symbol: 'GOOG', price: 319.125, change: -1.635, changePercent: -0.5097, timestamp: 1700000004000 },
      },
      // 7. Pre-market missing snapshot.previous_close (price 101, early_trading_change_percent +1%)
      {
        ...base,
        symbol: 'AMD',
        marketStatus: preStatus,
        snapshot: {
          symbol: 'AMD',
          price: 101,
          early_trading_change_percent: 1,
        },
        realTimePrice: { ...row, symbol: 'AMD', price: 101, change: 1, changePercent: 1, previousClose: 100 },
      },
      // 8. After-hours missing snapshot.previous_close (only regular_trading_change: -4, late_trading_change_percent: -1, live price 96.5)
      {
        ...base,
        symbol: 'AMD',
        marketStatus: postStatus,
        snapshot: {
          symbol: 'AMD',
          price: 96.5,
          regular_trading_change: -4,
          late_trading_change_percent: -1,
        },
        realTimePrice: { ...row, symbol: 'AMD', price: 96.5, change: -3.5, changePercent: -3.5, previousClose: 100 },
      },
      // 9. After-hours snapshot with live_tick_at and realTimePrice without timestamp (company page only recognizes realTimePrice.timestamp as tick)
      {
        ...base,
        symbol: 'AMD',
        marketStatus: postStatus,
        snapshot: {
          symbol: 'AMD',
          price: 102,
          regular_close: 100,
          previous_close: 99,
          last_minute_close: 101,
          late_trading_change_percent: 1,
          live_tick_at: 1700000005000,
        },
        realTimePrice: { ...row, symbol: 'AMD', price: 102, change: 3, changePercent: 3.03, previousClose: 99 },
      },
    ];

    const quoteDataVariants: Array<StockQuoteInputs['quoteData']> = [
      null,
      { previousClose: 100, avgVolume: 2_500_000, yearHigh: 400, yearLow: 200 },
    ];

    // DALTON-HOOK(extended-hours-quotes): Run every case both without quoteData and with quoteData.previousClose=100; only the 6 pre-market prior-session fields may differ from legacy.
    for (const qd of quoteDataVariants) {
      for (const baseInput of baseCases) {
        const input: StockQuoteInputs = { ...baseInput, quoteData: qd };
        const actual = deriveStockQuote(input);
        const legacy = legacyDeriveStockQuote(input);

        const isPreWithRegularMove =
          legacy.ext?.type === 'pre' &&
          (input.snapshot?.regular_trading_change != null ||
            input.snapshot?.regular_trading_change_percent != null);

        const expectedPhase =
          input.marketStatus === preStatus ? 'pre'
            : input.marketStatus === postStatus ? 'post'
              : input.marketStatus === openStatus ? 'open'
                : legacy.phase;

        if (isPreWithRegularMove && legacy.ext) {
          const expectedPreChange = input.snapshot?.regular_trading_change ?? null;
          const prePriorClose =
            expectedPreChange != null ? legacy.ext.settledClose - expectedPreChange : null;
          const expectedPrePct =
            input.snapshot?.regular_trading_change_percent ??
            (expectedPreChange != null && prePriorClose
              ? (expectedPreChange / prePriorClose) * 100
              : null);
          const expectedPreTone = toneOf(expectedPreChange ?? expectedPrePct);

          // Explicitly list the allowed exception fields:
          // phase (resolved once from marketStatus) + the 6 pre-market prior-session fields:
          // headline.change, headline.pct, headline.tone, ext.settledChange, ext.settledChangePct, ext.settledTone
          expect(actual).toEqual({
            ...legacy,
            phase: expectedPhase,
            headline: {
              ...legacy.headline,
              change: expectedPreChange,
              pct: expectedPrePct,
              tone: expectedPreTone,
            },
            ext: {
              ...legacy.ext,
              settledChange: expectedPreChange,
              settledChangePct: expectedPrePct,
              settledTone: expectedPreTone,
            },
          });
        } else {
          expect(actual).toEqual({ ...legacy, phase: expectedPhase });
        }
      }
    }

    // Explicitly verify sub-cent ext.change === 0.01 without tick:
    const subCentQuote = deriveStockQuote(baseCases[3]);
    expect(subCentQuote.ext?.change).toBe(0.01);

    // Explicitly verify snapshot.live_tick_at without realTimePrice.timestamp keeps legacy 101 / +1 / 1%:
    const noTimestampTickQuote = deriveStockQuote(baseCases[8]);
    expect(noTimestampTickQuote.ext).toMatchObject({
      type: 'post',
      price: 101,
      change: 1,
      pct: 1,
    });
  });
});

describe('quoteDotState', () => {
  const dot = (snapshot: StockQuoteInputs['snapshot']) => quoteDotState(deriveStockQuote({ ...base, snapshot }));

  it('keeps a delay neutral and warns only on stale or short-of-close data', () => {
    expect(dot({ symbol: 'AMD', tier: 'delayed_15m' })).toBe('delayed');
    expect(dot({ symbol: 'AMD', tier: 'eod' })).toBe('delayed');
    expect(dot({ symbol: 'AMD', freshness: { label: 'stale', measured: true } })).toBe('warning');
    expect(dot({ symbol: 'AMD', freshness: { label: 'incomplete', measured: true } })).toBe('warning');
  });

  it('reads a current REST print as realtime and leaves the venue states alone', () => {
    expect(dot({ symbol: 'AMD', freshness: { label: 'live', measured: true } })).toBe('realtime');
    expect(quoteDotState(deriveStockQuote({ ...base, marketPhase: 'closed', snapshot: { symbol: 'AMD', freshness: { label: 'stale', measured: true } } }))).toBe('closed');
  });
});

describe('quoteSessionText', () => {
  const t = ((key: string) => key) as unknown as TFunction;
  it('names the overnight session, live feed or not, rather than reading Live or Delayed', () => {
    const live = deriveStockQuote({ ...base, wsStatus: 'connected', wsHasData: true, marketPhase: 'overnight' });
    expect(live.status).toBe('live');
    expect(quoteSessionText(t, live)).toBe('marketView:quote.overnight');
    expect(quoteSessionText(t, deriveStockQuote({ ...base, marketPhase: 'overnight' }))).toBe('marketView:quote.overnight');
  });
});
