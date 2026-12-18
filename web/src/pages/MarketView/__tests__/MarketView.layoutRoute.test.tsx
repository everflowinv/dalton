// DALTON-HOOK(watchlist): Dalton MarketView route tests (returnTo reveal across timeframe and tab switches, layout/comment landing)
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { localAuthMock } from '@/test/mocks/auth'; // DALTON-HOOK(test-isolation)
vi.mock('@/contexts/AuthContext', (importOriginal) => localAuthMock(importOriginal)); // DALTON-HOOK(test-isolation)
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type React from 'react';
import type { Library } from '@/packs/finance/marketLayouts/useMarketLayouts';

const mocks = vi.hoisted(() => ({
  ws: {
    prices: new Map(),
    connectionStatus: 'connected',
    dataLevel: null,
    langalphaDataEnabled: false,
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
  },
}));

vi.mock('@/config/brand', async (importActual) => ({
  ...(await importActual<typeof import('@/config/brand')>()),
  isDaltonBuild: true,
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => false,
  getIsMobileSnapshot: () => false,
}));

vi.mock('@/packs/finance/marketLayouts/library', async (importActual) => {
  const actual = await importActual<typeof import('@/packs/finance/marketLayouts/library')>();
  return {
    ...actual,
    listLayouts: vi.fn().mockResolvedValue([]),
  };
});

vi.mock('@/packs/finance/marketLayouts/LayoutSurface', () => ({
  LayoutSurface: ({
    library,
    symbol,
    trail,
  }: {
    library: Library;
    symbol: string;
    trail?: React.ReactNode;
  }) => (
    <div
      data-testid="layout-surface"
      data-symbol={symbol}
      data-layout-key={library.keyId ?? ''}
      data-layout-name={library.layout?.name ?? ''}
    >
      {trail}
    </div>
  ),
}));

vi.mock('../components/StockHeader', () => ({ default: () => <div data-testid="stock-header" /> }));
vi.mock('../components/MarketChart', () => ({
  default: ({
    symbol,
    interval,
    onIntervalChange,
    toolbarTrail,
    comments,
  }: {
    symbol: string;
    interval: string;
    onIntervalChange?: (iv: string) => void;
    toolbarTrail?: React.ReactNode;
    comments?: { ui: { focus: { path: string; commentId: string } | null } };
  }) => {
    const focus = comments?.ui.focus;
    return (
      <div
        data-testid="market-chart"
        data-symbol={symbol}
        data-interval={interval}
        data-focus={focus ? `${focus.path}#${focus.commentId}` : ''}
      >
        <button type="button" data-testid="switch-1hour" onClick={() => onIntervalChange?.('1hour')}>
          1hour
        </button>
        {toolbarTrail}
      </div>
    );
  },
}));
vi.mock('../components/MarketChatPanel', () => ({
  default: ({
    hidden,
    onReturnToChat,
  }: {
    hidden?: boolean;
    onReturnToChat?: () => void;
  }) => (
    <div
      data-testid="market-chat-panel"
      data-hidden={String(Boolean(hidden))}
      data-has-return={String(Boolean(onReturnToChat))}
    />
  ),
}));
vi.mock('../components/quoteList/QuoteList', () => ({ QuoteList: () => <div data-testid="quote-list" /> }));
vi.mock('../components/quoteList/QuoteListDrawer', () => ({ QuoteListDrawer: () => null }));
vi.mock('../components/CompanyOverviewPanel', () => ({ default: () => null }));
vi.mock('../contexts/MarketDataWSContext', () => ({
  MarketDataWSProvider: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  useMarketDataWSContext: () => mocks.ws,
}));
vi.mock('../hooks/useStockData', () => ({
  useStockData: () => ({
    stockInfo: null,
    realTimePrice: null,
    snapshotData: null,
    overviewData: null,
    overviewLoading: false,
    overlayData: null,
    marketStatus: null,
  }),
}));
vi.mock('../hooks/useStockQuoteModel', () => ({ useStockQuoteModel: () => ({}) }));
vi.mock('../hooks/useChartLegendSlots', () => ({ useChartLegendSlots: () => ({}) }));
vi.mock('../hooks/useRestoredWorkspace', () => ({
  useRestoredWorkspace: () => ({
    selectedWorkspaceId: 'ws-1',
    pending: false,
    select: vi.fn(),
    workspaces: [{ workspace_id: 'ws-1', name: 'Workspace 1' }],
  }),
}));
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({
    data: { workspaces: [{ workspace_id: 'ws-1', name: 'Workspace 1' }], total: 1 },
    isFetchedAfterMount: true,
    isSuccess: true,
  }),
}));
vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: () => ({ data: { workspace_id: 'ws-1', name: 'Workspace 1' } }),
}));
vi.mock('@/pages/ChatAgent/utils/api', async (importActual) => ({
  ...(await importActual<Record<string, unknown>>()),
  getSkills: vi.fn().mockResolvedValue([]),
  getModelMetadata: vi.fn().mockResolvedValue({}),
  getHomeWorkspace: vi.fn().mockResolvedValue({ workspace_id: 'home-ws', status: 'running', is_home: true }),
}));

import MarketView from '../MarketView';

function LocationProbe() {
  const loc = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="location-search">{loc.search}</div>
      <button
        type="button"
        data-testid="switch-tab-aapl-same-return"
        onClick={() => navigate('/market?symbol=AAPL&returnTo=%2Fchat%2Fws-1')}
      >
        AAPL tab
      </button>
    </>
  );
}

function renderAt(initialEntry: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route
            path="/market"
            element={
              <>
                <MarketView />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('MarketView layout selection with persisted Dalton tf param', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('keeps the selected layout active after switching timeframe to 1hour on /market?symbol=NVDA', async () => {
    renderAt('/market?symbol=NVDA');

    expect(screen.getByTestId('market-chart')).toHaveAttribute('data-symbol', 'NVDA');

    // Switch single-chart timeframe to 1hour (persists ?tf=1hour in Dalton).
    fireEvent.click(screen.getByTestId('switch-1hour'));
    await waitFor(() => {
      const params = new URLSearchParams(screen.getByTestId('location-search').textContent ?? '');
      expect(params.get('symbol')).toBe('NVDA');
      expect(params.get('tf')).toBe('1hour');
    });

    // Open the layout menu and pick an example layout.
    const pickerTrigger = document.querySelector<HTMLButtonElement>('button.layout-switch');
    expect(pickerTrigger).not.toBeNull();
    fireEvent.click(pickerTrigger!);

    const layoutChoice = await screen.findByRole('button', { name: /three timeframes/i });
    fireEvent.click(layoutChoice);

    // Selecting a layout clears single-chart `tf` in the same URL update, so
    // MarketView does not drop `layout` on the next route effect.
    await waitFor(() => {
      expect(screen.getByTestId('layout-surface')).toHaveAttribute('data-layout-key', 'three-timeframes');
    });
    const finalParams = new URLSearchParams(screen.getByTestId('location-search').textContent ?? '');
    expect(finalParams.get('layout')).toBe('three-timeframes');
    expect(finalParams.get('symbol')).toBe('NVDA');
    expect(finalParams.has('tf')).toBe(false);
    expect(screen.queryByTestId('market-chart')).toBeNull();
  });

  it('still drops layout when landing on a chart link carrying both tf and layout', async () => {
    renderAt('/market?symbol=NVDA&tf=1hour&layout=trend');

    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toHaveAttribute('data-interval', '1hour');
    });
    const params = new URLSearchParams(screen.getByTestId('location-search').textContent ?? '');
    expect(params.has('layout')).toBe(false);
    expect(params.get('tf')).toBe('1hour');
  });

  it('still drops layout and focuses comment when landing on a chart comment link', async () => {
    renderAt('/market?symbol=NVDA&tf=1day&comment=c-99&layout=trend');

    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toHaveAttribute('data-focus', 'NVDA:1day#c-99');
    });
    const params = new URLSearchParams(screen.getByTestId('location-search').textContent ?? '');
    expect(params.has('layout')).toBe(false);
    expect(params.has('comment')).toBe(false);
  });

  it('does not re-expand a hidden chat when changing timeframe on a route with persisted returnTo', async () => {
    localStorage.removeItem('market-prefs');
    renderAt('/market?symbol=NVDA&returnTo=%2Fchat%2Fws-1');

    // Landing on a returnTo route shows chat and wires the return path.
    const chatPanel = screen.getByTestId('market-chat-panel');
    expect(chatPanel).toHaveAttribute('data-hidden', 'false');
    expect(chatPanel).toHaveAttribute('data-has-return', 'true');

    // User hides chat via the toolbar toggle button.
    const hideBtn = document.querySelector<HTMLButtonElement>('button[aria-expanded="true"]');
    expect(hideBtn).not.toBeNull();
    fireEvent.click(hideBtn!);
    await waitFor(() => {
      expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-hidden', 'true');
    });

    // Switching timeframe updates ?tf= in URL while keeping returnTo persisted;
    // chat must remain hidden and return path must remain intact.
    fireEvent.click(screen.getByTestId('switch-1hour'));
    await waitFor(() => {
      const params = new URLSearchParams(screen.getByTestId('location-search').textContent ?? '');
      expect(params.get('tf')).toBe('1hour');
      expect(params.get('returnTo')).toBe('/chat/ws-1');
    });
    expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-hidden', 'true');
    expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-has-return', 'true');
  });

  it('re-expands chat when switching to another ticker tab carrying the same returnTo', async () => {
    localStorage.removeItem('market-prefs');
    renderAt('/market?symbol=NVDA&returnTo=%2Fchat%2Fws-1');

    // User hides chat on the NVDA tab.
    const hideBtn = document.querySelector<HTMLButtonElement>('button[aria-expanded="true"]');
    expect(hideBtn).not.toBeNull();
    fireEvent.click(hideBtn!);
    await waitFor(() => {
      expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-hidden', 'true');
    });

    // Switching to another MarketView tab (AAPL) that carries the same returnTo reveals chat.
    fireEvent.click(screen.getByTestId('switch-tab-aapl-same-return'));
    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toHaveAttribute('data-symbol', 'AAPL');
      expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-hidden', 'false');
    });
    expect(screen.getByTestId('market-chat-panel')).toHaveAttribute('data-has-return', 'true');
  });
});
