import { useMemo, type ReactNode } from 'react';
import { motion } from '@/lib/framer';
import { TickerLabel } from '@/components/TickerLogo';
import { ListingText } from '@/packs/finance/dalton/ListingText'; // DALTON-HOOK(listing-names)
import { SkeletonBar } from '@/components/ui/skeleton';
import { useLastShape } from '@/lib/lastShape';
import { TWEEN } from '@/lib/motion';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { Pencil, Trash2, Eye, EyeOff } from 'lucide-react';
import { deriveQuoteDisplay, roundQuote2, SESSION_LABEL, type MarketStatusInput } from '@/lib/quotes'; // DALTON-HOOK(extended-hours-quotes)
import { DASH, formatList, integer } from '@/lib/format';
import { useLocale } from '@/hooks/useLocale';
import { formatMoney, quoteCurrency } from '@/lib/bars';
import {
  ContextMenu,
  ContextMenuTrigger,
  ContextMenuContent,
  ContextMenuItem,
} from '@/components/ui/context-menu';
import { TermChange } from '@/packs/finance/chat/TermMarks';
import { TermKV } from '@/pages/ChatAgent/components/charts/TermCard';
import type { WatchlistRow } from '../../hooks/useWatchlistData';
import type { PortfolioRow } from '../../hooks/usePortfolioData';
import { portfolioSummary } from './_holdingsHelpers';
import {
  formatPortfolioMoney,
  normalizePortfolioCurrency,
} from '../../utils/portfolioSummary';
import { RowExtraContextMenu } from '../../components/dalton/RowExtraContextMenu'; // DALTON-HOOK(watchlist)
import { ExtendedHours } from '@/packs/finance/dalton/ExtendedHours'; // DALTON-HOOK(watchlist)

type MarketStatusData = MarketStatusInput;

/** The watchlist's table: a row per symbol, its last price and the day's move. */
export function WatchlistTable({ children }: { children: ReactNode }) {
  const { t } = useTranslation();
  return (
    <table className="term-table dash-table">
      <thead>
        <tr>
          <th>{t('dashboard:widgets.holdings.colSymbol')}</th>
          <th className="term-num">{t('dashboard:widgets.holdings.colLast')}</th>
          <th className="term-num">{t('dashboard:widgets.holdings.colChange')}</th>
        </tr>
      </thead>
      <tbody>{children}</tbody>
    </table>
  );
}

/** The holdings' table: what is held, its worth, and its gain since bought. */
export function PortfolioTable({ children }: { children: ReactNode }) {
  const { t } = useTranslation();
  return (
    <table className="term-table dash-table">
      <thead>
        <tr>
          <th>{t('dashboard:widgets.holdings.colSymbol')}</th>
          <th>{t('dashboard:widgets.holdings.colShares')}</th>
          <th className="term-num">{t('dashboard:widgets.holdings.colValue')}</th>
          <th className="term-num">{t('dashboard:widgets.holdings.colPl')}</th>
        </tr>
      </thead>
      <tbody>{children}</tbody>
    </table>
  );
}

interface WatchlistRowItemProps {
  item: WatchlistRow;
  marketStatus: MarketStatusData | null;
  onDelete?: (id: string) => void;
  /** The row's paperclip, set at the end of the symbol's cell. */
  attach?: ReactNode;
  /** Optional extra context-menu items (DALTON-HOOK(watchlist)). */
  extraMenuItems?: ReactNode;
}

export function WatchlistRowItem({ item, marketStatus, onDelete, attach, extraMenuItems }: WatchlistRowItemProps) {
  const { t } = useTranslation();
  const locale = useLocale();
  const navigate = useNavigate();
  const hasQuote = item.quoteAvailable !== false;
  const hasId = !!item.watchlist_item_id;
  // A watchlist mixes venues: prefer the currency the snapshot was quoted in,
  // with the row's own listing suffix as the fallback for older payloads. An
  // index level prints bare.
  const code = quoteCurrency(item.currency, item.symbol, item.assetClass);
  // DALTON-HOOK(extended-hours-quotes): Derive main quote and extended-hours figures from shared deriveQuoteDisplay.
  const quoteDisplay = deriveQuoteDisplay(item, marketStatus);
  const extType = quoteDisplay.session === 'regular' ? null : quoteDisplay.session;
  const extLabel = extType ? SESSION_LABEL[extType].short : null;
  const mainPrice = quoteDisplay.mainPrice;
  const mainChange = quoteDisplay.mainChange;
  const mainChangePct = quoteDisplay.mainChangePct;
  const extDisplayPrice = quoteDisplay.extPrice;
  const extPct = quoteDisplay.extChangePct;

  const row = (
    <motion.tr
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={TWEEN.quick}
      className="row-attach-host"
      data-clickable=""
      onClick={() => navigate(`/market?symbol=${encodeURIComponent(item.symbol)}`)}
    >
      <td className="term-fill term-code term-strong dash-attach-cell">
        <TickerLabel symbol={item.symbol} className="flex min-w-0 items-center"><ListingText symbol={item.symbol} /></TickerLabel>{/* DALTON-HOOK(listing-names) */}
        {attach}
      </td>
      <td className="term-num">
        {/* DALTON-HOOK(extended-hours-quotes): Regular close as main price; extPrice on extended line. */}
        {hasQuote && mainPrice != null
          ? formatMoney(item.places && item.places > 2 ? Number(mainPrice) : roundQuote2(Number(mainPrice)), code, locale, { upTo: item.places })
          : 'N/A'}
      </td>
      <td
        className="term-num"
        title={hasQuote && mainChange != null ? formatMoney(item.places && item.places > 2 ? Number(mainChange) : roundQuote2(Number(mainChange)), code, locale, { signed: true, upTo: item.places }) : undefined}
      >
        {!hasQuote ? (
          <span className="term-t3">N/A</span>
        ) : mainChangePct != null ? (
          <TermChange value={roundQuote2(Number(mainChangePct))} />
        ) : (
          <span className="term-t3">{DASH}</span>
        )}
        {hasQuote && extType && extLabel && extDisplayPrice != null && extPct != null && (
          <span className="block">
            <ExtendedHours label={extLabel} price={formatMoney(item.places && item.places > 2 ? Number(extDisplayPrice) : roundQuote2(Number(extDisplayPrice)), code, locale, { upTo: item.places })} pct={roundQuote2(Number(extPct))} />
          </span>
        )}
      </td>
    </motion.tr>
  );

  if (hasId) {
    return (
      <ContextMenu>
        <ContextMenuTrigger asChild>{row}</ContextMenuTrigger>
        <ContextMenuContent>
          {extraMenuItems /* DALTON-HOOK(watchlist) */}
          <ContextMenuItem variant="destructive" onSelect={() => onDelete?.(String(item.watchlist_item_id))}>
            <Trash2 className="h-3.5 w-3.5" />
            {t('dashboard:widgets.holdings.delete')}
          </ContextMenuItem>
        </ContextMenuContent>
      </ContextMenu>
    );
  }
  return <RowExtraContextMenu row={row} menuItems={extraMenuItems} />; // DALTON-HOOK(watchlist)
}

interface PortfolioRowItemProps {
  item: PortfolioRow;
  marketStatus: MarketStatusData | null;
  valuesHidden: boolean;
  onEdit?: (row: PortfolioRow) => void;
  onDelete?: (id: string) => void;
  /** The row's paperclip, set at the end of the symbol's cell. */
  attach?: ReactNode;
  /** Optional extra context-menu items (DALTON-HOOK(watchlist)). */
  extraMenuItems?: ReactNode;
}

export function PortfolioRowItem({
  item,
  marketStatus,
  valuesHidden,
  onEdit,
  onDelete,
  attach,
  extraMenuItems,
}: PortfolioRowItemProps) {
  const { t } = useTranslation();
  const locale = useLocale();
  const navigate = useNavigate();
  const hasQuote = item.quoteAvailable !== false;
  const currency = normalizePortfolioCurrency(item.currency);
  const hasId = !!item.user_portfolio_id;

  // DALTON-HOOK(extended-hours-quotes): Derive main price and extended-hours figures from shared deriveQuoteDisplay.
  const quoteDisplay = deriveQuoteDisplay(item, marketStatus);
  const extType = quoteDisplay.session === 'regular' ? null : quoteDisplay.session;
  const extLabel = extType ? SESSION_LABEL[extType].short : null;
  const mainPrice = quoteDisplay.mainPrice;
  const extDisplayPrice = quoteDisplay.extPrice;
  const extPct = quoteDisplay.extChangePct;
  const displayMarketValue =
    hasQuote && item.marketValue != null
      ? formatPortfolioMoney(item.marketValue, currency, locale)
      : 'N/A';
  // The price the row stands at, kept for the value's tooltip: the regular
  // close while an extended session runs, as the change beside it measures.
  const displayPrice =
    hasQuote && mainPrice != null
      ? formatMoney(
          item.places && item.places > 2 ? Number(mainPrice) : roundQuote2(Number(mainPrice)),
          currency,
          locale,
          { upTo: item.places },
        )
      : undefined;

  const row = (
    <motion.tr
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={TWEEN.quick}
      className="row-attach-host"
      data-clickable=""
      onClick={() => navigate(`/market?symbol=${encodeURIComponent(item.symbol)}`)}
    >
      {/* DALTON-HOOK(listing-names): yield width from the name column so shares keep room on narrow cards */}
      <td className="term-fill term-code term-strong">
        <TickerLabel symbol={item.symbol} className="flex min-w-0 items-center"><ListingText symbol={item.symbol} nameOnly /></TickerLabel>{/* DALTON-HOOK(listing-names) */}
      </td>
      <td className="term-t3 dash-attach-cell">
        {valuesHidden
          ? t('dashboard:widgets.holdings.sharesHidden')
          : item.quantity != null
            ? t('dashboard:widgets.holdings.shares', { n: integer(Number(item.quantity), locale) })
            : ''}
        {attach}
      </td>
      <td className="term-num" title={valuesHidden ? undefined : displayPrice}>
        {valuesHidden ? '******' : displayMarketValue}
      </td>
      <td className="term-num">
        {/* DALTON-HOOK(extended-hours-quotes): separate unrealized P&L % from extended-hours quote badge */}
        {hasQuote && item.unrealizedPlPercent != null ? (
          <TermChange value={roundQuote2(Number(item.unrealizedPlPercent))} />
        ) : (
          <span className="term-t3">N/A</span>
        )}
        {hasQuote && extType && extLabel && extDisplayPrice != null && extPct != null && (
          <span className="block">
            <ExtendedHours label={extLabel} price={formatMoney(item.places && item.places > 2 ? Number(extDisplayPrice) : roundQuote2(Number(extDisplayPrice)), currency, locale, { upTo: item.places })} pct={roundQuote2(Number(extPct))} />
          </span>
        )}
      </td>
    </motion.tr>
  );

  if (hasId) {
    return (
      <ContextMenu>
        <ContextMenuTrigger asChild>{row}</ContextMenuTrigger>
        <ContextMenuContent>
          {extraMenuItems /* DALTON-HOOK(watchlist) */}
          <ContextMenuItem onSelect={() => onEdit?.(item)}>
            <Pencil className="h-3.5 w-3.5" />
            {t('dashboard:widgets.holdings.edit')}
          </ContextMenuItem>
          <ContextMenuItem variant="destructive" onSelect={() => onDelete?.(String(item.user_portfolio_id))}>
            <Trash2 className="h-3.5 w-3.5" />
            {t('dashboard:widgets.holdings.delete')}
          </ContextMenuItem>
        </ContextMenuContent>
      </ContextMenu>
    );
  }
  return <RowExtraContextMenu row={row} menuItems={extraMenuItems} />; // DALTON-HOOK(watchlist)
}

interface HoldingsAddButtonProps {
  label: string;
  onClick?: () => void;
}

/** `+ Add symbol` under the list, in the cards' voice for a list's foot. */
export function HoldingsAddButton({ label, onClick }: HoldingsAddButtonProps) {
  return (
    <button type="button" onClick={onClick} className="term-more widget-drag-cancel" aria-label={label}>
      + {label}
    </button>
  );
}

/** The symbols a P/L leaves out, three at most before a count of the rest. */
function listSymbols(symbols: string[], locale: string, more: (n: number) => string): string {
  return formatList(symbols.length > 3 ? [...symbols.slice(0, 3), more(symbols.length - 3)] : symbols, locale);
}

interface PortfolioNavSummaryProps {
  rows: PortfolioRow[];
  valuesHidden: boolean;
  onToggleHidden: () => void;
}

/** What the holdings are worth, one line per currency, over what they cost
 *  and what they have made. */
export function PortfolioNavSummary({ rows, valuesHidden, onToggleHidden }: PortfolioNavSummaryProps) {
  const { t } = useTranslation();
  const locale = useLocale();
  const summaries = useMemo(() => portfolioSummary(rows), [rows]);
  const visibleSummaries = useMemo(
    () => summaries.filter((summary) => summary.totalValue !== 0),
    [summaries],
  );
  const label = visibleSummaries.length > 1 ? t('dashboard:widgets.holdings.navByCurrency') : t('dashboard:widgets.holdings.nav');

  return (
    <div className="mb-2">
      <div className="term-line">
        <span className="term-label term-t3">{label}</span>
        <button
          type="button"
          onClick={onToggleHidden}
          className="widget-card__icon-btn term-push widget-drag-cancel"
          aria-label={valuesHidden ? t('dashboard:widgets.holdings.showValues') : t('dashboard:widgets.holdings.hideValues')}
        >
          {valuesHidden ? <EyeOff size={12} /> : <Eye size={12} />}
        </button>
      </div>
      {valuesHidden ? (
        <div className="term-line">
          <span className="term-big term-hero">********</span>
        </div>
      ) : visibleSummaries.length > 0 ? (
        visibleSummaries.map((summary) => (
          <div key={summary.currency} className="mt-1">
            <div className="term-line">
              <span className="term-big term-hero">{formatPortfolioMoney(summary.totalValue, summary.currency, locale)}</span>
              {summary.totalCost > 0 && <TermChange value={summary.totalPlPct} />}
            </div>
            {summary.totalCost > 0 && (
              <div className="term-figures">
                <TermKV
                  cols={1}
                  pairs={[
                    [t('dashboard:widgets.holdings.cost'), formatPortfolioMoney(summary.totalCost, summary.currency, locale)],
                    [
                      t('dashboard:widgets.holdings.totalPl'),
                      (summary.isPlPositive ? '+' : '-') +
                        formatPortfolioMoney(Math.abs(summary.totalPl), summary.currency, locale),
                    ],
                  ]}
                />
              </div>
            )}
            {summary.totalCost > 0 && summary.uncosted.length > 0 && (
              <div className="term-line term-word term-t3 mt-1">
                {t('dashboard:widgets.holdings.plExcludes', {
                  symbols: listSymbols([...new Set(summary.uncosted.map((h) => h.symbol))], locale, (n) => t('dashboard:widgets.holdings.andMore', { n })),
                  currency: summary.currency,
                })}
              </div>
            )}
          </div>
        ))
      ) : (
        <div className="term-line">
          <span className="term-big term-hero">--</span>
        </div>
      )}
    </div>
  );
}

// DALTON-HOOK(watchlist): add 'coverage' skeleton row default alongside watchlist and portfolio
const SKELETON_ROWS = { coverage: 5, watchlist: 5, portfolio: 3 } as const;
const MAX_SKELETON_ROWS = 10;

/** The wrapper holds its size even when the previous list was empty and
 * there are no skeleton rows. Only a successful read can update the count. */
export function useHoldingsSkeleton(
  list: keyof typeof SKELETON_ROWS,
  { loading, loaded, rows }: { loading: boolean; loaded: boolean; rows: readonly unknown[] },
) {
  const last = useLastShape(`dashboard:${list}.rows`, loaded ? rows.length : null);
  const showSkeleton = loading && rows.length === 0;
  return {
    showSkeleton,
    skeletonRows: Math.min(last ?? SKELETON_ROWS[list], MAX_SKELETON_ROWS),
    fitProps: {
      'data-fit-hold': showSkeleton || undefined,
      'data-fit-error': (!loading && !loaded) || undefined,
    },
  };
}

interface HoldingsSkeletonProps {
  count: number;
  /** The table's columns, so each bar sits where its figure will. */
  cols?: number;
}

/** Rows of the table's own cells with bars in them, so each is as tall as the
 *  row that replaces it. */
export function HoldingsSkeleton({ count, cols = 3 }: HoldingsSkeletonProps) {
  return (
    <>
      {Array.from({ length: count }).map((_, i) => (
        <tr key={i}>
          {Array.from({ length: cols }).map((__, c) => (
            <td key={c} className={c === 0 ? 'term-fill' : 'term-num'}>
              <SkeletonBar style={{ width: c === 0 ? '3.5em' : '4.5em' }} />
            </td>
          ))}
        </tr>
      ))}
    </>
  );
}
