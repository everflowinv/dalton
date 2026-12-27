import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Check, ChevronDown, RefreshCw, Star, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useLocale } from '@/hooks/useLocale';
import { useIsMobile } from '@/hooks/useIsMobile'; // DALTON-HOOK(mobile-web)
import { WatchlistOpenWorkspaceButton } from '@/packs/finance/dalton/WatchlistOpenWorkspaceButton'; // DALTON-HOOK(mobile-web)
import { DASH } from '@/lib/format';
import { formatMoney, quoteCurrency } from '@/lib/bars';
import { listingName } from '@/packs/finance/dalton/listingName';
import { quoteKey, roundQuote2, type MarketStatusInput, type QuoteRow } from '@/lib/quotes';
import {
  ExtendedHours,
  formatExtendedQuotePrice,
  resolveExtendedHoursDisplay,
  type ResolvedExtendedHoursDisplay,
} from '@/packs/finance/dalton/ExtendedHours';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import {
  WATCHLIST_TIERS,
  customColumnSlug,
  isCustomColumnKey,
  isSortableWatchlistColumn,
  type PersonalWatchlistCompany,
  type ValuationStatus,
  type WatchlistAnyColumnKey,
  type WatchlistColumnKey,
  type WatchlistCustomColumn,
  type WatchlistMetricRow,
  type WatchlistTier,
} from '@/lib/dalton/watchlist';

export type WatchlistSortField = 'ticker' | WatchlistAnyColumnKey;

export interface WatchlistFullTableProps {
  companies: readonly PersonalWatchlistCompany[];
  metrics: Record<string, WatchlistMetricRow>;
  quotes?: Record<string, QuoteRow | undefined>;
  marketStatus?: MarketStatusInput | null;
  metricsLoading: boolean;
  visibleColumns: readonly WatchlistAnyColumnKey[];
  customColumns?: readonly WatchlistCustomColumn[];
  pendingCustomColumnSymbols?: ReadonlySet<string>;
  customColumnsError?: string | null;
  customColumnsErrorCode?: string | null;
  groupedByTier: boolean;
  holdingSymbols: ReadonlySet<string>;
  sortField?: WatchlistSortField | null;
  sortDir?: 'asc' | 'desc';
  onSortChange?: (field: WatchlistSortField | null, dir: 'asc' | 'desc') => void;
  initialScrollTop?: number;
  onScrollTopChange?: (scrollTop: number) => void;
  onSelectSymbol: (symbol: string) => void;
  onRequestTierChange: (company: PersonalWatchlistCompany, nextTier: WatchlistTier) => void;
  onRequestRemove: (company: PersonalWatchlistCompany) => void;
  onOpenWorkspace?: (workspaceId: string) => void;
}

const TIER_LABEL_KEY: Record<WatchlistTier, string> = {
  core: 'marketView:watchlist.tiers.core',
  watch: 'marketView:watchlist.tiers.watch',
  radar: 'marketView:watchlist.tiers.radar',
};

const COL_LABEL_KEY: Record<WatchlistColumnKey, string> = {
  tier: 'marketView:watchlist.columns.tier',
  price: 'marketView:watchlist.columns.price',
  chg_1d: 'marketView:watchlist.columns.chg_1d',
  chg_1w: 'marketView:watchlist.columns.chg_1w',
  chg_1m: 'marketView:watchlist.columns.chg_1m',
  chg_3m: 'marketView:watchlist.columns.chg_3m',
  chg_ytd: 'marketView:watchlist.columns.chg_ytd',
  chg_1y: 'marketView:watchlist.columns.chg_1y',
  pe_fy1: 'marketView:watchlist.columns.pe_fy1',
  pe_fy2: 'marketView:watchlist.columns.pe_fy2',
  eps_growth_fy2: 'marketView:watchlist.columns.eps_growth_fy2',
  range_52w: 'marketView:watchlist.columns.range_52w',
  rsi_14d: 'marketView:watchlist.columns.rsi_14d',
  rsi_30d: 'marketView:watchlist.columns.rsi_30d',
  vol_ratio_5_20: 'marketView:watchlist.columns.vol_ratio_5_20',
  market_cap: 'marketView:watchlist.columns.market_cap',
  next_earnings: 'marketView:watchlist.columns.next_earnings',
  peer_group: 'marketView:watchlist.columns.peer_group',
  tags: 'marketView:watchlist.columns.tags',
};

const TIER_ORDER: Record<WatchlistTier, number> = { core: 0, watch: 1, radar: 2 };

const MARKET_CAP_CURRENCY_GROUP_ORDER: Record<string, number> = {
  USD: 0,
  HKD: 1,
  CNY: 2,
  EUR: 3,
  GBP: 4,
  JPY: 5,
};

function resolveMarketCapCurrency(
  company: PersonalWatchlistCompany,
  metric: WatchlistMetricRow | undefined,
): string | null {
  return quoteCurrency(metric?.market_cap_currency ?? metric?.currency ?? null, company.ticker, 'equity');
}

function compareCurrencyGroup(curA: string | null, curB: string | null): number {
  if (curA === curB) return 0;
  if (curA == null) return 1;
  if (curB == null) return -1;
  const rankA = MARKET_CAP_CURRENCY_GROUP_ORDER[curA] ?? 999;
  const rankB = MARKET_CAP_CURRENCY_GROUP_ORDER[curB] ?? 999;
  if (rankA !== rankB) return rankA - rankB;
  return curA.localeCompare(curB);
}

function signedPctColor(val: number | null | undefined): string {
  if (val == null || val === 0) return 'var(--color-text-secondary)';
  return val > 0 ? 'var(--color-profit)' : 'var(--color-loss)';
}

function formatSignedPct(val: number | null | undefined): string {
  if (val == null) return DASH;
  return `${val > 0 ? '+' : ''}${val.toFixed(2)}%`;
}

export function WatchlistFullTable({
  companies,
  metrics,
  quotes,
  marketStatus = null,
  metricsLoading,
  visibleColumns,
  customColumns = [],
  pendingCustomColumnSymbols,
  customColumnsError = null,
  customColumnsErrorCode = null,
  groupedByTier,
  holdingSymbols,
  sortField: controlledSortField,
  sortDir: controlledSortDir,
  onSortChange,
  initialScrollTop = 0,
  onScrollTopChange,
  onSelectSymbol,
  onRequestTierChange,
  onRequestRemove,
  onOpenWorkspace,
}: WatchlistFullTableProps): React.ReactElement {
  const { t } = useTranslation();
  const isMobile = useIsMobile(); // DALTON-HOOK(mobile-web)
  const locale = useLocale();
  const [internalSortField, setInternalSortField] = useState<WatchlistSortField | null>(null);
  const [internalSortDir, setInternalSortDir] = useState<'asc' | 'desc'>('desc');
  const sortField = controlledSortField !== undefined ? controlledSortField : internalSortField;
  const sortDir = controlledSortDir !== undefined ? controlledSortDir : internalSortDir;
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const restoredScrollRef = useRef(false);

  const customColumnBySlug = useMemo(() => {
    const map = new Map<string, WatchlistCustomColumn>();
    for (const col of customColumns) {
      if (col?.slug) map.set(col.slug, col);
    }
    return map;
  }, [customColumns]);

  useEffect(() => {
    if (restoredScrollRef.current) return;
    if (initialScrollTop > 0 && scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = initialScrollTop;
      restoredScrollRef.current = true;
    }
  }, [initialScrollTop, companies.length]);

  const toggleSort = (field: WatchlistSortField) => {
    if (!isSortableWatchlistColumn(field)) return;
    let nextField: WatchlistSortField | null = field;
    let nextDir: 'asc' | 'desc';
    if (sortField === field) {
      nextDir = sortDir === 'desc' ? 'asc' : 'desc';
    } else {
      nextDir = field === 'ticker' || field === 'tier' || field === 'next_earnings' ? 'asc' : 'desc';
    }
    if (onSortChange) {
      onSortChange(nextField, nextDir);
    } else {
      setInternalSortField(nextField);
      setInternalSortDir(nextDir);
    }
  };

  const extendedDisplayByTicker = useMemo(() => {
    const out: Record<string, ResolvedExtendedHoursDisplay> = {};
    for (const company of companies) {
      const m = metrics[company.ticker];
      if (company.is_private || m?.is_private) continue;
      const quote = quotes?.[quoteKey(company.ticker)];
      if (!quote) continue;
      out[company.ticker] = resolveExtendedHoursDisplay(quote, marketStatus, {
        symbol: company.ticker,
        fallbackCurrency: m?.currency ?? null,
        locale,
      });
    }
    return out;
  }, [companies, metrics, quotes, marketStatus, locale]);

  const sortedCompanies = useMemo(() => {
    const list = [...companies];
    if (!sortField) return list;
    const dir = sortDir === 'asc' ? 1 : -1;
    const metricValue = (c: PersonalWatchlistCompany): number | string | null => {
      const m = metrics[c.ticker];
      const extInfo = extendedDisplayByTicker[c.ticker];
      const inExtSession = extInfo != null && extInfo.session !== 'regular';
      if (isCustomColumnKey(sortField)) {
        if (c.is_private || m?.is_private) return null;
        const slug = customColumnSlug(sortField);
        if (!slug) return null;
        const raw = m?.custom_columns?.[slug];
        return typeof raw === 'number' && Number.isFinite(raw) ? raw : null;
      }
      switch (sortField) {
        case 'ticker':
          return c.ticker;
        case 'tier':
          return TIER_ORDER[c.tier] ?? 9;
        case 'price':
          return c.is_private
            ? null
            : inExtSession
              ? extInfo.mainPrice
              : (m?.price ?? null);
        case 'chg_1d':
          return inExtSession
            ? (extInfo.mainChangePct != null ? roundQuote2(extInfo.mainChangePct) : null)
            : (m?.chg_1d ?? null);
        case 'chg_1w':
          return m?.chg_1w ?? null;
        case 'chg_1m':
          return m?.chg_1m ?? null;
        case 'chg_3m':
          return m?.chg_3m ?? null;
        case 'chg_ytd':
          return m?.chg_ytd ?? null;
        case 'chg_1y':
          return m?.chg_1y ?? null;
        case 'pe_fy1':
          return m?.pe_fy1 ?? null;
        case 'pe_fy2':
          return m?.pe_fy2 ?? null;
        case 'eps_growth_fy2':
          return m?.eps_growth_fy2 ?? null;
        case 'range_52w':
          return m?.position_52w ?? null;
        case 'rsi_14d':
          return m?.rsi_14d ?? null;
        case 'rsi_30d':
          return m?.rsi_30d ?? null;
        case 'vol_ratio_5_20':
          return m?.vol_ratio_5_20 ?? null;
        case 'market_cap':
          return m?.market_cap ?? null;
        case 'next_earnings':
          return m?.next_earnings ?? null;
        case 'peer_group':
          return c.peer_group ?? null;
        case 'tags':
          return c.tags && c.tags.length > 0 ? c.tags.join(', ') : null;
        default:
          return null;
      }
    };
    list.sort((a, b) => {
      if (sortField === 'market_cap') {
        const ma = metrics[a.ticker];
        const mb = metrics[b.ticker];
        const va = ma?.market_cap ?? null;
        const vb = mb?.market_cap ?? null;
        if (va == null && vb == null) return a.ticker.localeCompare(b.ticker);
        if (va == null) return 1;
        if (vb == null) return -1;
        // Group by quote currency (unknown currency last) so HKD/CNY/USD are never mixed as one unit
        const curDiff = compareCurrencyGroup(
          resolveMarketCapCurrency(a, ma),
          resolveMarketCapCurrency(b, mb),
        );
        if (curDiff !== 0) return curDiff;
        const capDiff = (va - vb) * dir;
        return capDiff !== 0 ? capDiff : a.ticker.localeCompare(b.ticker);
      }
      const va = metricValue(a);
      const vb = metricValue(b);
      if (va == null && vb == null) return a.ticker.localeCompare(b.ticker);
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === 'string' && typeof vb === 'string') {
        return va.localeCompare(vb) * dir;
      }
      return (Number(va) - Number(vb)) * dir;
    });
    return list;
  }, [companies, metrics, extendedDisplayByTicker, sortField, sortDir]);

  const sections = useMemo(() => {
    if (!groupedByTier) {
      return [{ tier: null as WatchlistTier | null, rows: sortedCompanies }];
    }
    return WATCHLIST_TIERS.map((tier) => ({
      tier,
      rows: sortedCompanies.filter((c) => c.tier === tier),
    })).filter((s) => s.rows.length > 0);
  }, [groupedByTier, sortedCompanies]);

  const formatCustomColumnValue = (
    val: number,
    colDef: WatchlistCustomColumn | undefined,
    currencyCode: string | null,
  ): string => {
    const decimals = Math.max(0, Math.min(4, Number.isFinite(colDef?.decimals) ? Number(colDef?.decimals) : 2));
    const fmt = colDef?.format_type ?? 'number';
    if (fmt === 'percent') {
      return `${val > 0 ? '+' : ''}${val.toFixed(decimals)}%`;
    }
    if (fmt === 'multiple') {
      return `${val.toFixed(decimals)}x`;
    }
    if (fmt === 'currency') {
      return formatMoney(val, currencyCode, locale, { compact: Math.abs(val) >= 1_000_000 });
    }
    return val.toFixed(decimals);
  };

  const renderMetricCell = (company: PersonalWatchlistCompany, col: WatchlistAnyColumnKey) => {
    const m = metrics[company.ticker];
    const isUnlisted = Boolean(company.is_private || m?.is_private);

    if (isCustomColumnKey(col)) {
      const slug = customColumnSlug(col) ?? '';
      const colDef = customColumnBySlug.get(slug);
      if (isUnlisted) {
        return (
          <td
            key={col}
            data-column-key={col}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {DASH}
          </td>
        );
      }
      const rawVal = m?.custom_columns?.[slug];
      const numVal = typeof rawVal === 'number' && Number.isFinite(rawVal) ? rawVal : null;
      const isPending = numVal == null && Boolean(pendingCustomColumnSymbols?.has(company.ticker.toUpperCase()));
      const hasCustomError = Boolean(customColumnsErrorCode || customColumnsError);
      const isTimeoutError =
        customColumnsErrorCode === 'eval_timeout' ||
        (!customColumnsErrorCode && Boolean(customColumnsError) && isPending);
      if (isPending) {
        const pendingTitle = isTimeoutError
          ? t('marketView:watchlist.customColumns.timeoutPendingTooltip')
          : t('marketView:watchlist.customColumns.pendingTooltip');
        return (
          <td
            key={col}
            data-column-key={col}
            data-custom-column-status="pending"
            title={pendingTitle}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            <span className="inline-flex items-center gap-1 justify-end">
              <RefreshCw className="h-3 w-3 animate-spin" />
              <span>{t('marketView:watchlist.customColumns.pending')}</span>
            </span>
          </td>
        );
      }
      if (numVal == null) {
        let emptyTitle: string | undefined = colDef?.description || undefined;
        if (customColumnsErrorCode === 'eval_timeout') {
          emptyTitle = t('marketView:watchlist.customColumns.timeoutTooltip');
        } else if (customColumnsErrorCode === 'max_symbols_exceeded') {
          emptyTitle = t('marketView:watchlist.customColumns.maxSymbolsTooltip');
        } else if (hasCustomError) {
          emptyTitle = t('marketView:watchlist.customColumns.errorTooltip');
        }
        return (
          <td
            key={col}
            data-column-key={col}
            data-custom-column-status={hasCustomError ? 'error' : 'empty'}
            title={emptyTitle}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {metricsLoading && !m ? '…' : DASH}
          </td>
        );
      }
      const code = quoteCurrency(m?.currency ?? null, company.ticker, 'equity');
      const formatted = formatCustomColumnValue(numVal, colDef, code);
      const color =
        colDef?.format_type === 'percent' ? signedPctColor(numVal) : 'var(--color-text-primary)';
      return (
        <td
          key={col}
          data-column-key={col}
          data-custom-column-status="ok"
          title={colDef?.description || undefined}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{ color }}
        >
          {formatted}
        </td>
      );
    }

    if (col === 'peer_group') {
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-left text-xs whitespace-nowrap"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          {company.peer_group || DASH}
        </td>
      );
    }

    if (col === 'tags') {
      const tags = company.tags ?? [];
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-left text-xs whitespace-nowrap"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          {tags.length > 0 ? tags.join(', ') : DASH}
        </td>
      );
    }

    if (col === 'tier') {
      return (
        <td key={col} className="px-2.5 py-2 whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                data-testid={`watchlist-tier-badge-${company.ticker}`}
                aria-label={t('marketView:watchlist.changeTierAria', { symbol: company.ticker })}
                className="inline-flex items-center gap-1 text-xs rounded-full px-2 py-0.5 border font-medium cursor-pointer"
                style={{
                  backgroundColor: 'var(--color-bg-page)',
                  borderColor: 'var(--color-border-muted)',
                  color: 'var(--color-text-primary)',
                }}
              >
                <span>{t(TIER_LABEL_KEY[company.tier])}</span>
                <ChevronDown className="h-3 w-3 opacity-60 shrink-0" aria-hidden="true" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="start"
              className="min-w-[96px]"
              onClick={(e) => e.stopPropagation()}
            >
              <DropdownMenuRadioGroup
                value={company.tier}
                onValueChange={(value) => {
                  const nextTier = value as WatchlistTier;
                  if (nextTier !== company.tier) onRequestTierChange(company, nextTier);
                }}
              >
                {WATCHLIST_TIERS.map((tierOpt) => (
                  <DropdownMenuRadioItem
                    key={tierOpt}
                    value={tierOpt}
                    className="text-xs flex items-center justify-between gap-2"
                  >
                    <span>{t(TIER_LABEL_KEY[tierOpt])}</span>
                    {company.tier === tierOpt && <Check className="h-3 w-3 shrink-0" aria-hidden="true" />}
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuContent>
          </DropdownMenu>
        </td>
      );
    }

    if (isUnlisted && col !== 'pe_fy1' && col !== 'pe_fy2' && col !== 'eps_growth_fy2') {
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          {col === 'price' ? t('marketView:watchlist.unlisted') : DASH}
        </td>
      );
    }

    if (col === 'price') {
      const extInfo = extendedDisplayByTicker[company.ticker];
      const inExtSession = extInfo != null && extInfo.session !== 'regular';
      const code = extInfo?.currency ?? quoteCurrency(m?.currency ?? null, company.ticker, 'equity');
      const mainPrice = inExtSession ? extInfo.mainPrice : (m?.price ?? null);
      const extBadge = extInfo?.ext ?? null;
      return (
        <td
          key={col}
          className={`px-2.5 ${extBadge ? 'py-1.5' : 'py-2'} text-right text-xs font-medium tabular-nums whitespace-nowrap leading-tight`}
          style={{ color: 'var(--color-text-primary)' }}
        >
          <span className="block leading-tight">
            {mainPrice != null
              ? formatExtendedQuotePrice(mainPrice, code, locale, extInfo?.places)
              : !inExtSession && metricsLoading
                ? '…'
                : DASH}
          </span>
          {extBadge && (
            <span className="block leading-none mt-0.5">
              <ExtendedHours label={extBadge.label} price={extBadge.price} pct={extBadge.pct} />
            </span>
          )}
        </td>
      );
    }

    if (
      col === 'chg_1d' ||
      col === 'chg_1w' ||
      col === 'chg_1m' ||
      col === 'chg_3m' ||
      col === 'chg_ytd' ||
      col === 'chg_1y'
    ) {
      const extInfo = col === 'chg_1d' ? extendedDisplayByTicker[company.ticker] : undefined;
      const inExtSession = extInfo != null && extInfo.session !== 'regular';
      const val =
        col === 'chg_1d' && inExtSession
          ? (extInfo.mainChangePct != null ? roundQuote2(extInfo.mainChangePct) : null)
          : m?.[col];
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{ color: signedPctColor(val) }}
        >
          {formatSignedPct(val)}
        </td>
      );
    }

    if (col === 'pe_fy1' || col === 'pe_fy2' || col === 'eps_growth_fy2') {
      const valMeta = m?.valuation;
      const cellStatus: ValuationStatus | undefined = isUnlisted
        ? 'unlisted'
        : col === 'pe_fy1'
          ? (valMeta?.pe_fy1_status ?? valMeta?.status)
          : col === 'pe_fy2'
            ? (valMeta?.pe_fy2_status ?? valMeta?.status)
            : (valMeta?.eps_growth_fy2_status ?? valMeta?.status);
      const numVal =
        col === 'pe_fy1'
          ? m?.pe_fy1
          : col === 'pe_fy2'
            ? m?.pe_fy2
            : m?.eps_growth_fy2;

      const fyEnd = col === 'pe_fy1' ? valMeta?.fy1_end : valMeta?.fy2_end;
      const fyMonth = fyEnd ? fyEnd.slice(0, 7) : null;
      const providerStr = valMeta?.provider ?? '';
      const analystsStr =
        valMeta?.analyst_count != null
          ? t('marketView:watchlist.valuation.analysts', { count: valMeta.analyst_count })
          : '';
      const metaParts = [
        fyMonth ? t('marketView:watchlist.valuation.fyEnd', { date: fyMonth }) : '',
        providerStr ? t('marketView:watchlist.valuation.source', { provider: providerStr }) : '',
        analystsStr,
      ].filter(Boolean);

      if (cellStatus === 'unlisted') {
        return (
          <td
            key={col}
            data-valuation-status="unlisted"
            title={t('marketView:watchlist.unlisted')}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {t('marketView:watchlist.unlisted')}
          </td>
        );
      }

      if (cellStatus === 'loss') {
        return (
          <td
            key={col}
            data-valuation-status="loss"
            title={[t('marketView:watchlist.valuation.lossTooltip'), ...metaParts].join(' · ')}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap italic"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            NM
          </td>
        );
      }

      if (cellStatus === 'unit_unverified') {
        return (
          <td
            key={col}
            data-valuation-status="unit_unverified"
            title={t('marketView:watchlist.valuation.unitUnverifiedTooltip')}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {DASH}
          </td>
        );
      }

      if (cellStatus === 'rate_limited') {
        return (
          <td
            key={col}
            data-valuation-status="rate_limited"
            title={t('marketView:watchlist.valuation.rateLimitedTooltip')}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-warning)' }}
          >
            <span className="inline-flex items-center gap-1 justify-end">
              <RefreshCw className="h-3 w-3 animate-spin" />
              <span>{t('marketView:watchlist.valuation.rateLimitedLabel')}</span>
            </span>
          </td>
        );
      }

      if (cellStatus === 'loading') {
        return (
          <td
            key={col}
            data-valuation-status="loading"
            title={t('marketView:watchlist.loading')}
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            …
          </td>
        );
      }

      if (cellStatus === 'no_coverage' || numVal == null) {
        return (
          <td
            key={col}
            data-valuation-status={cellStatus ?? 'no_coverage'}
            title={
              !valMeta && metricsLoading
                ? t('marketView:watchlist.loading')
                : t('marketView:watchlist.valuation.noCoverageTooltip')
            }
            className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            {!valMeta && metricsLoading ? '…' : DASH}
          </td>
        );
      }

      const isStale = cellStatus === 'stale';
      const formatted =
        col === 'eps_growth_fy2'
          ? formatSignedPct(numVal)
          : `${numVal.toFixed(1)}x`;
      const tooltip = [
        ...(isStale ? [t('marketView:watchlist.valuation.staleTooltip')] : []),
        ...metaParts,
      ].join(' · ');

      return (
        <td
          key={col}
          data-valuation-status={isStale ? 'stale' : 'ok'}
          title={tooltip || undefined}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{
            color:
              col === 'eps_growth_fy2'
                ? signedPctColor(numVal)
                : 'var(--color-text-primary)',
          }}
        >
          <span className="inline-flex items-center gap-1 justify-end">
            <span>{formatted}</span>
            {isStale && (
              <span
                className="text-[9px] px-1 rounded"
                style={{
                  backgroundColor: 'var(--color-bg-elevated)',
                  color: 'var(--color-text-tertiary)',
                }}
              >
                {t('marketView:watchlist.valuation.staleBadge')}
              </span>
            )}
          </span>
        </td>
      );
    }

    if (col === 'range_52w') {
      const pos = m?.position_52w;
      return (
        <td key={col} className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap">
          {pos == null ? (
            <span style={{ color: 'var(--color-text-tertiary)' }}>{DASH}</span>
          ) : (
            <div className="inline-flex items-center gap-1.5 justify-end">
              <div
                className="w-14 h-1.5 rounded-full relative overflow-hidden"
                style={{ backgroundColor: 'var(--color-border-muted)' }}
                title={
                  m?.low_52w != null && m?.high_52w != null
                    ? `${m.low_52w.toFixed(2)} – ${m.high_52w.toFixed(2)}`
                    : undefined
                }
              >
                <span
                  className="absolute top-0 bottom-0 w-1.5 rounded-full"
                  style={{
                    left: `calc(${Math.max(0, Math.min(100, pos))}% - 3px)`,
                    backgroundColor: 'var(--color-accent-primary)',
                  }}
                />
              </div>
              <span style={{ color: 'var(--color-text-secondary)' }}>{pos.toFixed(0)}%</span>
            </div>
          )}
        </td>
      );
    }

    if (col === 'rsi_14d' || col === 'rsi_30d') {
      const val = m?.[col];
      const color =
        val == null
          ? 'var(--color-text-tertiary)'
          : val >= 70
            ? 'var(--color-loss)'
            : val <= 30
              ? 'var(--color-profit)'
              : 'var(--color-text-primary)';
      return (
        <td key={col} className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap" style={{ color }}>
          {val == null ? DASH : val.toFixed(1)}
        </td>
      );
    }

    if (col === 'vol_ratio_5_20') {
      const val = m?.vol_ratio_5_20;
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          {val == null ? DASH : `${val.toFixed(2)}x`}
        </td>
      );
    }

    if (col === 'market_cap') {
      const val = m?.market_cap;
      const code = resolveMarketCapCurrency(company, m);
      return (
        <td
          key={col}
          className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          {val != null ? formatMoney(val, code, locale, { compact: true }) : DASH}
        </td>
      );
    }

    // next_earnings
    return (
      <td
        key={col}
        className="px-2.5 py-2 text-right text-xs tabular-nums whitespace-nowrap"
        style={{ color: 'var(--color-text-secondary)' }}
      >
        {m?.next_earnings ?? DASH}
      </td>
    );
  };

  const renderSortIcon = (field: WatchlistSortField) => {
    if (sortField !== field) return null;
    return sortDir === 'asc' ? (
      <ArrowUp className="inline h-3 w-3 ml-0.5 shrink-0" />
    ) : (
      <ArrowDown className="inline h-3 w-3 ml-0.5 shrink-0" />
    );
  };

  const ariaSortFor = (field: WatchlistSortField): 'ascending' | 'descending' | 'none' | undefined => {
    if (!isSortableWatchlistColumn(field)) return undefined;
    if (sortField !== field) return 'none';
    return sortDir === 'asc' ? 'ascending' : 'descending';
  };

  return (
    <div
      ref={scrollContainerRef}
      onScroll={(e) => onScrollTopChange?.(e.currentTarget.scrollTop)}
      className="flex-1 min-h-0 overflow-auto"
    >
      <table className="w-full border-collapse text-left">
        <thead
          className="sticky top-0 z-10 border-b"
          style={{
            backgroundColor: 'var(--color-bg-card)',
            borderColor: 'var(--color-border-muted)',
          }}
        >
          <tr>
            {/* DALTON-HOOK(mobile-web): tighten sticky symbol column padding below md */}
            <th
              aria-sort={ariaSortFor('ticker')}
              className="sticky left-0 z-20 p-0 text-[11px] font-medium whitespace-nowrap select-none"
              style={{ backgroundColor: 'var(--color-bg-card)', color: 'var(--color-text-tertiary)' }}
            >
              <button
                type="button"
                onClick={() => toggleSort('ticker')}
                className="inline-flex w-full min-h-9 md:min-h-0 items-center justify-start gap-0.5 px-2 md:px-3 py-2 text-left cursor-pointer rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-(--color-accent-primary)"
              >
                <span>{t('marketView:watchlist.columns.symbolName')}</span>
                {renderSortIcon('ticker')}
              </button>
            </th>
            {visibleColumns.map((col) => {
              const customDef = isCustomColumnKey(col)
                ? customColumnBySlug.get(customColumnSlug(col) ?? '')
                : undefined;
              const headerLabel = isCustomColumnKey(col)
                ? (customDef?.label ?? col)
                : t(COL_LABEL_KEY[col]);
              const alignLeft = col === 'tier' || col === 'peer_group' || col === 'tags';
              const sortable = isSortableWatchlistColumn(col);
              return (
                <th
                  key={col}
                  data-column-key={col}
                  aria-sort={ariaSortFor(col)}
                  title={customDef?.description || undefined}
                  className={`text-[11px] font-medium whitespace-nowrap select-none ${
                    sortable ? 'p-0' : 'px-2.5 py-2'
                  } ${
                    alignLeft ? 'text-left' : 'text-right'
                  }`}
                  style={{ color: 'var(--color-text-tertiary)' }}
                >
                  {sortable ? (
                    <button
                      type="button"
                      onClick={() => toggleSort(col)}
                      className={`inline-flex w-full min-h-9 md:min-h-0 items-center gap-0.5 px-2.5 py-2 cursor-pointer rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-(--color-accent-primary) ${
                        alignLeft ? 'justify-start text-left' : 'justify-end text-right'
                      }`}
                    >
                      <span>{headerLabel}</span>
                      {renderSortIcon(col)}
                    </button>
                  ) : (
                    headerLabel
                  )}
                </th>
              );
            })}
            <th className="px-2 py-2 text-[11px] font-medium text-right" style={{ color: 'var(--color-text-tertiary)' }}>
              {t('marketView:watchlist.columns.actions')}
            </th>
          </tr>
        </thead>
        <tbody>
          {sections.map((section) => (
            <React.Fragment key={section.tier ?? 'all'}>
              {section.tier && (
                <tr
                  style={{
                    backgroundColor: 'var(--color-bg-page)',
                    borderBottom: '1px solid var(--color-border-muted)',
                  }}
                >
                  <td
                    colSpan={visibleColumns.length + 2}
                    className="px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wide"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {t(TIER_LABEL_KEY[section.tier])} · {section.rows.length}
                  </td>
                </tr>
              )}
              {section.rows.map((company) => {
                const isHeld = holdingSymbols.has(company.ticker.toUpperCase());
                // DALTON-HOOK(mobile-web): one open-workspace button; phones give it its own tap-sized slot
                // DALTON-HOOK(listing-names): a company saved without a name takes the quote's
                const companyName = company.name && company.name !== company.ticker
                  ? company.name
                  : listingName(company.ticker, quotes?.[quoteKey(company.ticker)]);
                const workspaceButton = company.workspace_id ? (
                  <WatchlistOpenWorkspaceButton ticker={company.ticker} workspaceId={company.workspace_id} mobile={isMobile} onOpenWorkspace={onOpenWorkspace} />
                ) : null;
                return (
                  <tr
                    key={company.ticker}
                    data-testid={`watchlist-row-${company.ticker}`}
                    onClick={() => onSelectSymbol(company.ticker)}
                    className="border-b cursor-pointer transition-colors hover:bg-(--color-bg-hover)"
                    style={{ borderColor: 'var(--color-border-muted)' }}
                  >
                    {/* DALTON-HOOK(mobile-web): narrow sticky symbol column below md with wrapping name/badges and dedicated workspace button slot */}
                    <td
                      className="sticky left-0 z-10 px-2 md:px-3 py-2 whitespace-normal md:whitespace-nowrap"
                      style={{ backgroundColor: 'var(--color-bg-card)' }}
                    >
                      <div className="flex items-start md:items-center gap-1 md:gap-1.5 min-w-[108px] max-w-[136px] md:min-w-[160px] md:max-w-none">
                        {company.is_pinned ? (
                          <Star className="h-3.5 w-3.5 shrink-0 fill-current mt-0.5 md:mt-0" style={{ color: 'var(--color-warning)' }} />
                        ) : (
                          <span className="w-3.5 shrink-0" />
                        )}
                        <div className="min-w-0 max-md:flex-1">
                          <div className="flex flex-wrap md:flex-nowrap items-center gap-x-1 gap-y-0.5 md:gap-1.5 min-w-0">
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                onSelectSymbol(company.ticker);
                              }}
                              className="inline-flex min-h-9 md:min-h-0 items-center font-mono text-xs font-semibold shrink-0 text-left hover:underline rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-(--color-accent-primary)"
                              style={{ color: 'var(--color-text-primary)' }}
                            >
                              {company.ticker}
                            </button>
                            {isHeld && (
                              // DALTON-HOOK(ui-contrast): use high-contrast secondary text token instead of --color-accent-light on light elevated bg
                              <span
                                className="text-[10px] px-1.5 py-0.2 rounded font-medium whitespace-normal break-words md:whitespace-nowrap"
                                style={{
                                  backgroundColor: 'var(--color-bg-elevated)',
                                  color: 'var(--color-text-secondary)',
                                }}
                              >
                                {t('marketView:watchlist.holdingBadge')}
                              </span>
                            )}
                            {company.workspace_id ? (
                              // DALTON-HOOK(mobile-web): desktop keeps the button beside the ticker
                              !isMobile && workspaceButton
                            ) : (
                              <span className="text-[10px] whitespace-normal break-words md:whitespace-nowrap" style={{ color: 'var(--color-text-tertiary)' }}>
                                {t('marketView:watchlist.noWorkspaceBadge')}
                              </span>
                            )}
                          </div>
                          {companyName && (
                            <div
                              className="text-[11px] whitespace-normal break-words md:whitespace-nowrap md:truncate md:max-w-[180px]"
                              style={{ color: 'var(--color-text-tertiary)' }}
                            >
                              {companyName}
                            </div>
                          )}
                        </div>
                        {/* DALTON-HOOK(mobile-web): phones place it in its own tap slot */}
                        {isMobile && workspaceButton}
                      </div>
                    </td>
                    {visibleColumns.map((col) => renderMetricCell(company, col))}
                    <td className="px-2 py-2 text-right whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                      <button
                        type="button"
                        aria-label={t('marketView:watchlist.removeAria', { symbol: company.ticker })}
                        onClick={() => onRequestRemove(company)}
                        className="inline-flex h-9 w-9 items-center justify-center rounded hover:bg-(--color-bg-hover) md:h-auto md:w-auto md:p-1"
                        style={{ color: 'var(--color-text-tertiary)' }}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </td>
                  </tr>
                );
              })}
            </React.Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}
