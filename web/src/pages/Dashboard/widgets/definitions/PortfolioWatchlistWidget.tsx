import { useRef, useState } from 'react'; // DALTON-HOOK(watchlist)
import { useTranslation } from 'react-i18next';
import { useLocale } from '@/hooks/useLocale';
import { useValuesHidden } from '@/components/orders/valuesHidden';
import { AnimatePresence } from '@/lib/framer';
import { SwapCell } from '@/components/ui/crossfade';
import { Wallet } from 'lucide-react';
import { useDashboardContext } from '../framework/DashboardDataContext';
import { registerWidget } from '../framework/WidgetRegistry';
import { useWidgetContextExport } from '@/lib/chatContext/contextSnapshot';
import { PortfolioWatchlistConfigSchema } from '../framework/configSchemas';
import { RowAttachButton } from '../../components/RowAttachButton';
import type { WidgetRenderProps } from '../types';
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
import { portfolioExporters, watchlistExporters } from './_holdingsExport';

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
  const [valuesHidden, toggleHidden] = useValuesHidden();

  // DALTON-HOOK(watchlist): auto-switch to non-empty coverage tab and persist defaultTab once
  daltonCoverage.useSyncCoverageDefaultTab({ savedDefaultTab, userPickedTabRef, coverage, activeTab, setActiveTab, updateConfig });

  // Snapshot exporter — full payload reflects whichever tab the user is viewing
  // (the agent should see what the user sees). Per-row attach delegates to the
  // active tab's row collection.
  // DALTON-HOOK(extended-hours-quotes): pass marketStatus so exported quotes carry pre/post/overnight fields
  const exportSource = { widgetType: 'personal.portfolioWatchlist', instanceId: instance.id, marketStatus, t };
  useWidgetContextExport(
    instance.id,
    activeTab === 'coverage'
      // DALTON-HOOK(watchlist): export personal three-tier watchlist tab snapshot
      ? {
          full: () => daltonCoverage.buildCoverageFullContextExport({ instanceId: instance.id, coverage, filteredRows: filteredCoverageRows, filteredTotalCount, coverageTier, marketStatus, headerLabel: t('dashboard:widgets.portfolioWatchlist.headerCoverage') }),
          rows: (rowId: string) => daltonCoverage.buildCoverageRowContextExport({ instanceId: instance.id, rowId, coverage, filteredRows: filteredCoverageRows, marketStatus, headerLabel: t('dashboard:widgets.portfolioWatchlist.headerCoverage') }),
        }
      : activeTab === 'watchlist'
        ? watchlistExporters(watchlist.rows, { ...exportSource, tab: 'watchlist', title: t('dashboard:widgets.portfolioWatchlist.headerWatchlist') })
        : portfolioExporters(portfolio.rows, { ...exportSource, tab: 'portfolio', title: t('dashboard:widgets.portfolioWatchlist.headerHoldings') }, locale),
  );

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
                            rowId={row.user_portfolio_id ?? row.symbol}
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
  defaultConfig: {},
  configSchema: PortfolioWatchlistConfigSchema,
  defaultSize: { w: 4, h: 18 },
  minSize: { w: 3, h: 10 },
  maxSize: { w: 12, h: 30 },
  fitToContent: true,
  rememberHeight: selectedTab,
});

export default PortfolioWatchlistWidget;
