import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocale } from '@/hooks/useLocale';
import { isDaltonBuild } from '@/config/brand'; // DALTON-HOOK(watchlist)
import { AnimatePresence } from '@/lib/framer';
import { SwapCell } from '@/components/ui/crossfade';
import { Wallet } from 'lucide-react';
import { useDashboardContext } from '../framework/DashboardDataContext';
import { registerWidget } from '../framework/WidgetRegistry';
import { useWidgetContextExport } from '@/lib/chatContext/contextSnapshot';
import {
  serializeQuoteRowsToMarkdown,
  serializeQuoteRowToMarkdown,
} from '../framework/snapshotSerializers';
import { wrapWidgetContext } from '@/lib/chatContext/wrapWidgetContext';
import { PortfolioWatchlistConfigSchema } from '../framework/configSchemas';
import { RowAttachButton } from '../../components/RowAttachButton';
import type { WidgetRenderProps } from '../types';
import { formatSignedPct2 } from '@/lib/quotes'; // DALTON-HOOK(extended-hours-quotes)
import { watchlistQuoteRow } from '../../hooks/useWatchlistData';
// DALTON-HOOK(watchlist): Personal Watchlist tab & helpers
import * as daltonCoverage from '../../components/dalton/CoverageWatchlistTab';
import type { WatchlistTier } from '@/lib/dalton/watchlist';
import type { PortfolioWatchlistTabKey } from '../../components/dalton/CoverageWatchlistTab';
import { WidgetCardMeta } from '../framework/widgetCardSlots';
import {
  HoldingsAddButton,
  HoldingsSkeleton,
  useHoldingsSkeleton,
  PortfolioNavSummary,
  PortfolioRowItem,
  PortfolioTable,
  WatchlistRowItem,
  WatchlistTable,
} from './_holdingsPrimitives';
import {
  formatPortfolioNavMarkdownLine,
  portfolioRowData,
  portfolioSummary,
  serializePortfolioRowsToMarkdown,
  serializePortfolioRowToMarkdown,
} from './_holdingsHelpers';

// DALTON-HOOK(watchlist): include personal 'coverage' tab first in Dalton builds
type PWTabKey = PortfolioWatchlistTabKey;

type PortfolioWatchlistConfig = {
  defaultTab?: PWTabKey;
  valuesHidden?: boolean;
};

function selectedTab(config: PortfolioWatchlistConfig): PWTabKey {
  return config.defaultTab ?? 'watchlist';
}

function PortfolioWatchlistWidget({
  instance,
  updateConfig,
}: WidgetRenderProps<PortfolioWatchlistConfig>) {
  const { t } = useTranslation();
  const locale = useLocale();
  const {
    coverage: rawCoverage,
    portfolio,
    portfolioHandlers,
    watchlist,
    watchlistHandlers,
    marketStatus,
  } = useDashboardContext();

  // DALTON-HOOK(watchlist): normalize coverage context, filter rows by tier, and enable right-click quick-add
  const coverage = daltonCoverage.normalizeCoverageContext(rawCoverage);
  const quickAddCoverage = daltonCoverage.useQuickAddToCoverage(coverage);
  const [coverageTier, setCoverageTier] = useState<WatchlistTier | 'all'>('all');
  const { rows: filteredCoverageRows, filteredTotalCount, quotesBridge } = daltonCoverage.useFilteredCoverageWatchlistRows(coverage, coverageTier);
  const savedDefaultTab = instance.config.defaultTab;
  const userPickedTabRef = useRef(false);
  const [activeTab, setActiveTab] = useState<PWTabKey>(() =>
    daltonCoverage.resolveInitialPortfolioWatchlistTab(savedDefaultTab, coverage.totalCount),
  );
  const [valuesHidden, setValuesHidden] = useState(!!instance.config.valuesHidden);

  useEffect(() => {
    if (savedDefaultTab || userPickedTabRef.current || !isDaltonBuild) return;
    if (coverage.loaded && coverage.totalCount > 0 && activeTab !== 'coverage') setActiveTab('coverage');
  }, [savedDefaultTab, coverage.loaded, coverage.totalCount, activeTab]);

  // Snapshot exporter — full payload reflects whichever tab the user is viewing
  // (the agent should see what the user sees). Per-row attach delegates to the
  // active tab's row collection.
  useWidgetContextExport(instance.id, {
    full: () => {
      // DALTON-HOOK(watchlist): export personal watchlist tab snapshot
      if (activeTab === 'coverage') {
        return daltonCoverage.buildCoverageFullContextExport({ instanceId: instance.id, coverage, filteredRows: filteredCoverageRows, filteredTotalCount, coverageTier, marketStatus, headerLabel: t('dashboard:widgets.portfolioWatchlist.headerCoverage') });
      }
      if (activeTab === 'watchlist') {
        // DALTON-HOOK(extended-hours-quotes): Pass marketStatus so full watchlist export includes extended-hours quotes.
        const rows = watchlist.rows.map((r) => watchlistQuoteRow(r, marketStatus));
        const body = serializeQuoteRowsToMarkdown(rows);
        const text = wrapWidgetContext(
          'personal.portfolioWatchlist',
          { tab: 'watchlist', count: rows.length },
          body,
        );
        return {
          widget_type: 'personal.portfolioWatchlist',
          widget_id: instance.id,
          label: `${t('dashboard:widgets.portfolioWatchlist.headerWatchlist')} · ${rows.length}`,
          description: rows.length ? `${rows.length} symbol${rows.length === 1 ? '' : 's'}` : 'empty',
          captured_at: new Date().toISOString(),
          text,
          data: { tab: 'watchlist', rows },
        };
      }
      // DALTON-HOOK(extended-hours-quotes): Pass marketStatus so portfolio export includes session and extended-hours quotes.
      const rows = portfolio.rows.map((r) => portfolioRowData(r, marketStatus));
      const summary = portfolioSummary(portfolio.rows);
      const navLine = formatPortfolioNavMarkdownLine(summary, locale);
      const lines: string[] = [];
      if (navLine) lines.push(navLine, '');
      lines.push(serializePortfolioRowsToMarkdown(rows));
      const text = wrapWidgetContext(
        'personal.portfolioWatchlist',
        { tab: 'portfolio', count: rows.length },
        lines.join('\n'),
      );
      return {
        widget_type: 'personal.portfolioWatchlist',
        widget_id: instance.id,
        label: `${t('dashboard:widgets.portfolioWatchlist.headerHoldings')} · ${rows.length}`,
        description: rows.length ? `${rows.length} holding${rows.length === 1 ? '' : 's'}` : 'empty',
        captured_at: new Date().toISOString(),
        text,
        data: { tab: 'portfolio', rows, summary },
      };
    },
    rows: (rowId: string) => {
      // DALTON-HOOK(watchlist): export single personal watchlist row
      if (activeTab === 'coverage') {
        return daltonCoverage.buildCoverageRowContextExport({ instanceId: instance.id, rowId, coverage, filteredRows: filteredCoverageRows, marketStatus, headerLabel: t('dashboard:widgets.portfolioWatchlist.headerCoverage') });
      }
      if (activeTab === 'watchlist') {
        const row = watchlist.rows.find((r) => (r.watchlist_item_id ?? r.symbol) === rowId);
        if (!row) return null;
        // DALTON-HOOK(extended-hours-quotes): Pass marketStatus so row export and label match screen session rules.
        const quote = watchlistQuoteRow(row, marketStatus);
        const body = serializeQuoteRowToMarkdown(quote);
        const text = wrapWidgetContext(
          'personal.portfolioWatchlist/row',
          { tab: 'watchlist', symbol: row.symbol },
          body,
        );
        const labelPct = quote.changePercent;
        return {
          widget_type: 'personal.portfolioWatchlist/row',
          widget_id: `${instance.id}/${rowId}`,
          label:
            row.symbol +
            (row.quoteAvailable !== false && labelPct !== undefined
              ? ` · ${formatSignedPct2(labelPct)}`
              : ''),
          description: t('dashboard:widgets.portfolioWatchlist.headerWatchlist'),
          captured_at: new Date().toISOString(),
          text,
          data: { row: quote, tab: 'watchlist' },
        };
      }
      const row = portfolio.rows.find((r) => (r.user_portfolio_id ?? r.symbol) === rowId);
      if (!row) return null;
      // DALTON-HOOK(extended-hours-quotes): Pass marketStatus to portfolioRowData/serializePortfolioRowToMarkdown and format label via formatSignedPct2.
      const body = serializePortfolioRowToMarkdown(row, marketStatus);
      const text = wrapWidgetContext(
        'personal.portfolioWatchlist/row',
        { tab: 'portfolio', symbol: row.symbol },
        body,
      );
      return {
        widget_type: 'personal.portfolioWatchlist/row',
        widget_id: `${instance.id}/${rowId}`,
        label:
          row.symbol +
          (row.quoteAvailable !== false && row.unrealizedPlPercent != null
            ? ` · ${formatSignedPct2(row.unrealizedPlPercent)}`
            : ''),
        description: t('dashboard:widgets.portfolioWatchlist.headerHoldings'),
        captured_at: new Date().toISOString(),
        text,
        data: { row: portfolioRowData(row, marketStatus), tab: 'portfolio' },
      };
    },
  });

  // The tabs dissolve in one cell at the same scroll offset, so a tab opens at
  // its top rather than out of view below a short list. The list scrolls in
  // its own box, or, once the widget is past its height cap, in the card's.
  const contentRef = useRef<HTMLDivElement>(null);
  const switchTab = (tab: PWTabKey) => {
    userPickedTabRef.current = true;
    if (tab !== activeTab) {
      contentRef.current?.scrollTo({ top: 0 });
      contentRef.current?.closest('.widget-card__body')?.scrollTo({ top: 0 });
    }
    setActiveTab(tab);
    updateConfig({ defaultTab: tab });
  };

  const toggleHidden = () => {
    const next = !valuesHidden;
    setValuesHidden(next);
    updateConfig({ valuesHidden: next });
  };

  const activeList =
    activeTab === 'coverage' ? coverage : activeTab === 'watchlist' ? watchlist : portfolio;
  const { showSkeleton, skeletonRows, fitProps } = useHoldingsSkeleton(activeTab, activeList);
  const hasRealHoldings = portfolio.hasRealHoldings;
  const activeCount =
    activeTab === 'coverage' ? coverage.totalCount : activeList.rows.length;

  // DALTON-HOOK(watchlist): tab order `[关注列表][自选股][持仓]` in Dalton builds
  const tabs = daltonCoverage.getPortfolioWatchlistTabs(t);

  return (
    <div className="widget-term dash-fill">
      {/* Held but unseen while the rows load: a count of 0 that turns into
          the real one reads as a change, not a load. */}
      {!showSkeleton && <WidgetCardMeta>{activeCount}</WidgetCardMeta>}
      <div className="dash-chips" role="group">
        {tabs.map((tab) => (
          <button
            key={tab.key}
            type="button"
            className="term-chip widget-drag-cancel"
            // Named outright: Terminal draws the chip's brackets as generated
            // content, which would otherwise be read as part of its name.
            aria-label={tab.label}
            aria-pressed={activeTab === tab.key}
            onClick={() => switchTab(tab.key)}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* The tabs dissolve in one grid cell, so a switch never passes through
          an empty widget. A tab the reader picks rises; the skeleton giving way
          to its rows crossfades, and rows present at first render never enter
          one by one. */}
      <div ref={contentRef} className="dash-scroll">
        <SwapCell
          as="div"
          className="items-start"
          riseKey={activeTab}
          sizeToIncoming
          swapKey={`${activeTab}:${showSkeleton ? 'loading' : 'ready'}`}
        >
          {/* DALTON-HOOK(watchlist): render personal watchlist tab panel via Dalton component */}
          {quotesBridge}
          {activeTab === 'coverage' ? (
            <div {...fitProps}>
              <daltonCoverage.CoverageWatchlistTabPanel instanceId={instance.id} coverage={coverage} filteredRows={filteredCoverageRows} filteredTotalCount={filteredTotalCount} coverageTier={coverageTier} onSelectTier={setCoverageTier} showSkeleton={showSkeleton} skeletonRows={skeletonRows} marketStatus={marketStatus} />
            </div>
          ) : activeTab === 'watchlist' ? (
            <div {...fitProps}>
              <WatchlistTable>
                {showSkeleton ? (
                  <HoldingsSkeleton count={skeletonRows} />
                ) : (
                  <AnimatePresence initial={false}>
                    {watchlist.rows.map((row) => (
                      <WatchlistRowItem
                        key={row.watchlist_item_id ?? row.symbol}
                        item={row}
                        marketStatus={marketStatus}
                        onDelete={watchlistHandlers.onDelete}
                        extraMenuItems={quickAddCoverage.renderMenuItems(row.symbol, Boolean(row.watchlist_item_id))} // DALTON-HOOK(watchlist)
                        attach={
                          <RowAttachButton
                            instanceId={instance.id}
                            rowId={String(row.watchlist_item_id ?? row.symbol)}
                          />
                        }
                      />
                    ))}
                  </AnimatePresence>
                )}
              </WatchlistTable>
              <HoldingsAddButton label={t('dashboard:widgets.portfolioWatchlist.addSymbol')} onClick={watchlistHandlers.onAdd} />
            </div>
          ) : (
            <div {...fitProps}>
              {hasRealHoldings && (
                <PortfolioNavSummary
                  rows={portfolio.rows}
                  valuesHidden={valuesHidden}
                  onToggleHidden={toggleHidden}
                />
              )}
              <PortfolioTable>
                {showSkeleton ? (
                  <HoldingsSkeleton count={skeletonRows} cols={4} />
                ) : (
                  <AnimatePresence initial={false}>
                    {portfolio.rows.map((row) => (
                      <PortfolioRowItem
                        key={row.user_portfolio_id ?? row.symbol}
                        item={row}
                        marketStatus={marketStatus}
                        valuesHidden={valuesHidden}
                        onEdit={portfolioHandlers.onEdit}
                        onDelete={portfolioHandlers.onDelete}
                        extraMenuItems={quickAddCoverage.renderMenuItems(row.symbol, Boolean(row.user_portfolio_id))} // DALTON-HOOK(watchlist)
                        attach={
                          <RowAttachButton
                            instanceId={instance.id}
                            rowId={String(row.user_portfolio_id ?? row.symbol)}
                          />
                        }
                      />
                    ))}
                  </AnimatePresence>
                )}
              </PortfolioTable>
              <HoldingsAddButton label={t('dashboard:widgets.portfolioWatchlist.addTransaction')} onClick={portfolioHandlers.onAdd} />
            </div>
          )}
        </SwapCell>
      </div>
      {quickAddCoverage.confirmModal /* DALTON-HOOK(watchlist) */}
    </div>
  );
}

registerWidget<PortfolioWatchlistConfig>({
  type: 'personal.portfolioWatchlist',
  titleKey: 'dashboard:widgets.portfolioWatchlist.title',
  cardTitleKey: 'dashboard:widgets.portfolioWatchlist.cardTitle',
  descriptionKey: 'dashboard:widgets.portfolioWatchlist.description',
  category: 'personal',
  icon: Wallet,
  component: PortfolioWatchlistWidget,
  // DALTON-HOOK(watchlist): omit defaultTab on newly added cards so non-empty personal watchlist defaults to 'coverage'
  defaultConfig: { valuesHidden: false },
  configSchema: PortfolioWatchlistConfigSchema,
  defaultSize: { w: 4, h: 18 },
  minSize: { w: 3, h: 10 },
  maxSize: { w: 12, h: 30 },
  fitToContent: true,
  rememberHeight: selectedTab,
});

export default PortfolioWatchlistWidget;
