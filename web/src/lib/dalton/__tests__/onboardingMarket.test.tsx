import { queryKeys } from '@/lib/queryKeys';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderHookWithProviders } from '@/test/utils';
import { emptyOnboardingPrefs } from '@/pages/Onboarding/onboardingPrefsSchema';
import type { OnboardingPrefs } from '@/pages/Onboarding/types';
import type { PersonalWatchlistCompany, PersonalWatchlistSummary } from '@/lib/dalton/watchlist';
import type { CommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';
import { matchDaltonMarketIntroRoute } from '@/packs/finance/dalton/marketIntroRoute';
import {
  DALTON_DEFAULT_MARKET_SYMBOL,
  resolveDaltonMarketTaskTarget,
} from '../onboardingMarket';

function makeSummary(parts: {
  core?: PersonalWatchlistCompany[];
  watch?: PersonalWatchlistCompany[];
  radar?: PersonalWatchlistCompany[];
} = {}): PersonalWatchlistSummary {
  const core = parts.core ?? [];
  const watch = parts.watch ?? [];
  const radar = parts.radar ?? [];
  return {
    ok: true,
    core,
    watch,
    radar,
    groups: [],
    stale_tickers: [],
    counts: {
      core: core.length,
      watch: watch.length,
      radar: radar.length,
      total: core.length + watch.length + radar.length,
      groups: 0,
    },
  };
}

const daltonState = vi.hoisted(() => ({
  isDaltonBuild: true,
  prefs: null as OnboardingPrefs | null,
}));

vi.mock('@/config/brand', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config/brand')>();
  return Object.defineProperty({ ...actual }, 'isDaltonBuild', {
    enumerable: true,
    get: () => daltonState.isDaltonBuild,
  });
});

const fetchPersonalWatchlistSpy = vi.fn<() => Promise<PersonalWatchlistSummary>>();

vi.mock('@/lib/dalton/watchlistQuery', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/watchlistQuery')>();
  return {
    ...actual,
    fetchPersonalWatchlist: () => fetchPersonalWatchlistSpy(),
    personalWatchlistQuery: { ...actual.personalWatchlistQuery, queryFn: () => fetchPersonalWatchlistSpy() },
  };
});

const markPageIntroSeen = vi.fn();
const markTaskDone = vi.fn();
vi.mock('@/pages/Onboarding/useOnboardingPrefs', () => ({
  useOnboardingPrefs: () => ({
    prefs: daltonState.prefs ?? emptyOnboardingPrefs(),
    isLoading: false,
    isLoaded: true,
    markPageIntroSeen,
    markTaskDone,
    dismissGettingStarted: vi.fn(),
    replayGuides: vi.fn(() => true),
    setLastSeenReleaseVersion: vi.fn(),
    ensureFirstRun: vi.fn(() => true),
    markWelcomeSkipped: vi.fn(),
    dismissChatAppsPrompt: vi.fn(),
    pinChatAppsPrompt: vi.fn(),
    resetAll: vi.fn(() => true),
  }),
}));

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: { user_id: 'u-dalton-1', onboarding_completed: true } }),
}));
vi.mock('@/hooks/useOnboardingRoute', () => ({
  useOnboardingRoute: () => ({ kind: 'done' }),
}));
vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => false,
}));
vi.mock('@/pages/ChatAgent/hooks/useThreadKind', () => ({
  useThreadKind: () => ({ kind: 'thread', reading: false }),
}));
vi.mock('@/config/hostMode', () => ({ HOST_MODE: 'oss', isPlatformMode: false }));
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({ data: { workspaces: [] } }),
}));
vi.mock('@/hooks/useOnboardingProgress', () => ({
  useOnboardingProgress: () => ({ progress: null }),
}));
vi.mock('@/pages/ChatAgent/components/viewers/html/comments/CommentTools', () => ({
  CommentTools: () => <div data-testid="file-comment-tools" />,
}));
vi.mock('@/pages/ChatAgent/components/filePanel/FileBotChip', () => ({
  FileBotChip: () => null,
}));
vi.mock('@/pages/ChatAgent/components/filePanel/ArtifactCrumbs', () => ({
  ArtifactCrumbs: () => <div data-testid="artifact-crumbs" />,
}));
vi.mock('@/pages/ChatAgent/components/PublishDialog', () => ({
  default: () => null,
}));

import { OnboardingProvider, useOnboarding } from '@/pages/Onboarding/OnboardingProvider';
import { GettingStartedLauncher } from '@/pages/Onboarding/engine/GettingStarted';
import { deployedTasksFor } from '@/pages/Onboarding/registry';
import { useFileComments } from '@/pages/ChatAgent/components/filePanel/useFileComments';

function Probe() {
  const { phase, activeIntro, gettingStarted } = useOnboarding();
  const marketTask = gettingStarted.tasks.find((t) => t.def.id === 'market');
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <span data-testid="phase">{phase}</span>
      <span data-testid="introId">{activeIntro?.id ?? 'none'}</span>
      <span data-testid="introSteps">{activeIntro?.steps.map((s) => s.id).join(',') ?? ''}</span>
      <span data-testid="marketTo">{marketTask?.def.to ?? ''}</span>
      <span data-testid="location">{pathname + search}</span>
      <button type="button" onClick={() => navigate('/market')}>
        go-watchlist
      </button>
      <GettingStartedLauncher />
    </div>
  );
}

function renderOnboarding(
  initialRoute: string,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialRoute]}>
        <OnboardingProvider>
          <Probe />
        </OnboardingProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Dalton onboarding market task helpers', () => {
  it('routes market task to the first non-private watchlist ticker and falls back to SPY', () => {
    const withWatchlist = makeSummary({
      core: [
        { ticker: 'PRIV1', name: 'Private Co', tier: 'core', is_private: true, sort_order: 0 },
        { ticker: 'NVDA', name: 'NVIDIA', tier: 'core', sort_order: 2 },
        { ticker: 'AAPL', name: 'Apple', tier: 'core', sort_order: 1 },
      ],
      watch: [
        { ticker: '0700.HK', name: 'Tencent', tier: 'watch', is_pinned: true, sort_order: 5 },
      ],
    });
    // Pinned company wins over non-pinned core companies (matches WatchlistWorkspace order)
    expect(resolveDaltonMarketTaskTarget(withWatchlist)).toBe('/market?symbol=0700.HK');

    const unpinnedCore = makeSummary({
      core: [
        { ticker: 'PRIV1', name: 'Private Co', tier: 'core', is_private: true, sort_order: 0 },
        { ticker: 'NVDA', name: 'NVIDIA', tier: 'core', sort_order: 2 },
        { ticker: 'AAPL', name: 'Apple', tier: 'core', sort_order: 1 },
      ],
    });
    expect(resolveDaltonMarketTaskTarget(unpinnedCore)).toBe('/market?symbol=AAPL');

    // Empty / private-only / missing watchlist falls back to SPY
    expect(resolveDaltonMarketTaskTarget(undefined)).toBe(`/market?symbol=${DALTON_DEFAULT_MARKET_SYMBOL}`);
    expect(resolveDaltonMarketTaskTarget(makeSummary())).toBe('/market?symbol=SPY');
    expect(
      resolveDaltonMarketTaskTarget(
        makeSummary({
          core: [{ ticker: 'PRIV1', name: 'Private Co', tier: 'core', is_private: true }],
        }),
      ),
    ).toBe('/market?symbol=SPY');
  });

  it('keeps visitRoute matching /market with or without symbol query', () => {
    const market = deployedTasksFor().find((t) => t.id === 'market');
    expect(market?.visitRoute?.('/market', '')).toBe(true);
    expect(market?.visitRoute?.('/market', '?symbol=MSFT')).toBe(true);
    expect(market?.visitRoute?.('/dashboard', '')).toBe(false);
  });

  it('matches the market intro only when a symbol is present in Dalton builds', () => {
    daltonState.isDaltonBuild = true;
    expect(matchDaltonMarketIntroRoute('/market', '')).toBe(false);
    expect(matchDaltonMarketIntroRoute('/market', '?symbol=')).toBe(false);
    expect(matchDaltonMarketIntroRoute('/market', '?symbol=AAPL')).toBe(true);
    expect(matchDaltonMarketIntroRoute('/market', '?layout=two-up')).toBe(true);
    expect(matchDaltonMarketIntroRoute('/dashboard', '?symbol=AAPL')).toBe(false);

    daltonState.isDaltonBuild = false;
    expect(matchDaltonMarketIntroRoute('/market', '')).toBe(true);
    expect(matchDaltonMarketIntroRoute('/market', '?symbol=AAPL')).toBe(true);
    expect(matchDaltonMarketIntroRoute('/dashboard', '')).toBe(false);
  });
});

describe('OnboardingProvider under Dalton build', () => {
  beforeEach(() => {
    localStorage.clear();
    daltonState.isDaltonBuild = true;
    daltonState.prefs = {
      ...emptyOnboardingPrefs(),
      firstRunAt: 1,
    };
    markPageIntroSeen.mockClear();
    markTaskDone.mockClear();
    fetchPersonalWatchlistSpy.mockReset();
  });

  it('navigates market task to first watchlist symbol and completes visitRoute on /market', async () => {
    fetchPersonalWatchlistSpy.mockResolvedValueOnce(
      makeSummary({
        core: [{ ticker: 'NVDA', name: 'NVIDIA', tier: 'core' }],
      }),
    );
    renderOnboarding('/settings');

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toBe('/market?symbol=NVDA');
    });
    expect(markTaskDone).toHaveBeenCalledWith('market');
  });

  it('waits for a delayed non-empty watchlist response instead of prematurely navigating to SPY', async () => {
    let resolveWatchlist!: (value: PersonalWatchlistSummary) => void;
    fetchPersonalWatchlistSpy.mockImplementationOnce(
      () =>
        new Promise<PersonalWatchlistSummary>((resolve) => {
          resolveWatchlist = resolve;
        }),
    );

    renderOnboarding('/settings');
    // Before click, task destination is not prematurely pinned to SPY
    expect(screen.getByTestId('marketTo').textContent).toBe('/market');

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    // While watchlist fetch is in flight, location stays on /settings (does NOT jump to SPY)
    await Promise.resolve();
    expect(screen.getByTestId('location').textContent).toBe('/settings');

    resolveWatchlist(
      makeSummary({
        core: [{ ticker: 'AAPL', name: 'Apple', tier: 'core' }],
      }),
    );
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toBe('/market?symbol=AAPL');
    });
    expect(markTaskDone).toHaveBeenCalledWith('market');
  });

  it('refetches over a cached empty watchlist instead of jumping to SPY while a refresh is pending', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(queryKeys.dalton.watchlist(), makeSummary());
    fetchPersonalWatchlistSpy.mockResolvedValueOnce(
      makeSummary({
        core: [{ ticker: 'MSFT', name: 'Microsoft', tier: 'core' }],
      }),
    );
    renderOnboarding('/settings', client);

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toBe('/market?symbol=MSFT');
    });
  });

  it('drops a pending market navigation once another task is clicked', async () => {
    let resolveWatchlist!: (value: PersonalWatchlistSummary) => void;
    fetchPersonalWatchlistSpy.mockImplementationOnce(
      () =>
        new Promise<PersonalWatchlistSummary>((resolve) => {
          resolveWatchlist = resolve;
        }),
    );
    renderOnboarding('/settings');

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    fireEvent.click(screen.getByRole('button', { name: /Choose your models/ }));
    const afterOther = screen.getByTestId('location').textContent;
    expect(afterOther).not.toBe('/settings');
    resolveWatchlist(makeSummary({ core: [{ ticker: 'AAPL', name: 'Apple', tier: 'core' }] }));
    await waitFor(() => expect(fetchPersonalWatchlistSpy).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId('location').textContent).toBe(afterOther);
  });

  it('falls back to /market?symbol=SPY when member watchlist is empty', async () => {
    fetchPersonalWatchlistSpy.mockResolvedValueOnce(makeSummary());
    renderOnboarding('/settings');

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toBe('/market?symbol=SPY');
    });
    expect(markTaskDone).toHaveBeenCalledWith('market');
  });

  it('navigates synchronously to /market without fetching watchlist in non-Dalton builds', () => {
    daltonState.isDaltonBuild = false;
    renderOnboarding('/settings');

    fireEvent.click(screen.getByRole('button', { name: /Check live markets/ }));
    expect(screen.getByTestId('location').textContent).toBe('/market');
    expect(fetchPersonalWatchlistSpy).not.toHaveBeenCalled();
  });

  it('shows market intro (ask, draw) and thread intro (chart) for all members including external members', () => {
    const { unmount } = renderOnboarding('/market?symbol=SPY');
    expect(screen.getByTestId('phase').textContent).toBe('pageIntro');
    expect(screen.getByTestId('introId').textContent).toBe('market');
    expect(screen.getByTestId('introSteps').textContent).toBe('ask,draw');
    unmount();

    renderOnboarding('/chat/t/thread-1');
    expect(screen.getByTestId('phase').textContent).toBe('pageIntro');
    expect(screen.getByTestId('introId').textContent).toBe('thread');
    expect(screen.getByTestId('introSteps').textContent.split(',')).toContain('chart');
  });

  it('suppresses market intro on the Dalton watchlist route and closes it without marking seen when leaving a chart', () => {
    const { unmount } = renderOnboarding('/market');
    expect(screen.getByTestId('phase').textContent).toBe('idle');
    expect(screen.getByTestId('introId').textContent).toBe('none');
    unmount();

    const { unmount: unmountEmpty } = renderOnboarding('/market?symbol=');
    expect(screen.getByTestId('phase').textContent).toBe('idle');
    expect(screen.getByTestId('introId').textContent).toBe('none');
    unmountEmpty();

    renderOnboarding('/market?symbol=AAPL');
    expect(screen.getByTestId('phase').textContent).toBe('pageIntro');
    expect(screen.getByTestId('introId').textContent).toBe('market');

    fireEvent.click(screen.getByRole('button', { name: 'go-watchlist' }));
    expect(screen.getByTestId('location').textContent).toBe('/market');
    expect(screen.getByTestId('phase').textContent).toBe('idle');
    expect(screen.getByTestId('introId').textContent).toBe('none');
    expect(markPageIntroSeen).not.toHaveBeenCalled();
  });

  it('keeps showing market intro on /market without symbol in non-Dalton builds', () => {
    daltonState.isDaltonBuild = false;
    const { unmount } = renderOnboarding('/market');
    expect(screen.getByTestId('phase').textContent).toBe('pageIntro');
    expect(screen.getByTestId('introId').textContent).toBe('market');
    unmount();

    renderOnboarding('/market?symbol=AAPL');
    expect(screen.getByTestId('phase').textContent).toBe('pageIntro');
    expect(screen.getByTestId('introId').textContent).toBe('market');
  });
});

describe('useFileComments external-member own-workspace comment access', () => {
  const fakeUi = {
    modeTab: null,
    setMode: vi.fn(),
    docOf: (_tab: string, p: string) => p,
    takesWords: () => true,
    commentOnWords: vi.fn(),
  } as unknown as CommentUi;

  it('exposes comment tools and view without version crumbs or dashboard pin when ownerArtifactActions is false', () => {
    const { result } = renderHookWithProviders(() =>
      useFileComments({
        workspaceId: 'ws-ext-1',
        tabId: 'tab-1',
        file: 'reports/memo.html',
        commentViewer: 'html',
        source: false,
        active: true,
        readAt: 1000,
        ui: fakeUi,
        canPublishMonitor: true,
        ownerArtifactActions: false,
        dismissSelection: vi.fn(),
      }),
    );

    expect(result.current.path).toBe('reports/memo.html');
    expect(result.current.view).not.toBeNull();
    expect(result.current.crumbs).toBeFalsy();
    const { container } = render(<>{result.current.tools}</>);
    expect(container.querySelector('[data-testid="file-comment-tools"]')).not.toBeNull();
    expect(container.querySelector('button')).toBeNull();
  });

  it('withholds comment tools and view when ui is undefined (e.g. colleague workspace)', () => {
    const { result } = renderHookWithProviders(() =>
      useFileComments({
        workspaceId: 'ws-colleague-1',
        tabId: 'tab-2',
        file: 'reports/memo.html',
        commentViewer: 'html',
        source: false,
        active: true,
        readAt: 1000,
        ui: undefined,
        canPublishMonitor: false,
        ownerArtifactActions: false,
        dismissSelection: vi.fn(),
      }),
    );

    expect(result.current.path).toBeNull();
    expect(result.current.view).toBeNull();
    expect(result.current.tools).toBeFalsy();
    expect(result.current.crumbs).toBeFalsy();
  });
});
