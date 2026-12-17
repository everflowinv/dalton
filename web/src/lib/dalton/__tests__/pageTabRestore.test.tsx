import { useLayoutEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate, type NavigateFunction } from 'react-router';
import { renderWithProviders } from '@/test/utils';
import type { FeatureState } from '@/types/api';

const h = vi.hoisted(() => ({
  features: [] as FeatureState[],
  isMobile: false,
  mutateAsync: vi.fn(async (_args: { key: string; enabled: boolean | null }) => [] as FeatureState[]),
}));

vi.mock('@/config/hostMode', async (original) => ({
  ...(await original<object>()),
  isPlatformMode: true,
}));
vi.mock('@/config/localUser', async (original) => ({
  ...(await original<object>()),
  hasAuthEnv: true,
}));
vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => h.isMobile }));
vi.mock('@/hooks/useFeatures', () => ({
  useFeatures: () => ({ data: h.features, isLoading: false }),
  useFeatureEnabled: (key: string) => h.features.some((f) => f.key === key && f.enabled),
  useSetFeatureOverride: () => ({ mutateAsync: h.mutateAsync }),
}));
vi.mock('@/hooks/useAppearance', () => ({
  useAppearance: () => ({
    cardStyle: 'balanced' as const,
    theme: 'dark' as const,
    pickStyle: vi.fn(async () => undefined),
    pickTheme: vi.fn(async () => undefined),
  }),
}));
vi.mock('@/pages/Settings/panels/usePreferenceWrite', () => ({
  useSaveFailureToast: () => (p: Promise<unknown>) => p,
}));

import { setStorageUser, userSessionStorage } from '@/lib/userStorage';
import { loadTabs, savedFrontTabPath, saveTabs, tabsRecord } from '@/components/PageTabs/pageTabsStorage';
import { PageTabsProvider } from '@/components/PageTabs/PageTabsProvider';
import {
  usePageTabActions,
  usePageTabs,
  type PageTabActions,
  type PageTabsState,
} from '@/components/PageTabs/pageTabsContext';
import { AppearancePanel } from '@/pages/Settings/panels/AppearancePanel';
import { SETTINGS } from '@/pages/Settings/sections';
import { setRestorePageTabs, shouldRestorePageTabs } from '../pageTabRestore';
import { FRESH_START_SESSION_KEY } from '../pageTabRestoreRead';

const pageTabsFeature = (overrides: Partial<FeatureState> = {}): FeatureState => ({
  key: 'page_tabs',
  label: 'Page tabs',
  description: '',
  enabled: true,
  gate: 'opt_out',
  min_tier: null,
  user_override: null,
  set_by_organization: false,
  ...overrides,
});

const savedStrip = tabsRecord({
  activeId: 't2',
  tabs: [
    { id: 't1', path: '/dashboard', title: 'Dashboard' },
    { id: 't2', path: '/market', title: 'Market' },
  ],
});

const seen: {
  path: string;
  tabs: PageTabsState | null;
  actions: PageTabActions | null;
  navigate: NavigateFunction | null;
} = {
  path: '',
  tabs: null,
  actions: null,
  navigate: null,
};

function TabsProbe() {
  const path = useLocation().pathname;
  const tabs = usePageTabs();
  const actions = usePageTabActions();
  const navigate = useNavigate();
  useLayoutEffect(() => {
    seen.path = path;
    seen.tabs = tabs;
    seen.actions = actions;
    seen.navigate = navigate;
  });
  return null;
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  h.features = [pageTabsFeature({ enabled: true })];
  h.isMobile = false;
  h.mutateAsync.mockReset();
  setStorageUser('u1');
});

afterEach(() => {
  cleanup();
  setStorageUser(null);
});

describe('restore page tabs preference (storage & PageTabsProvider)', () => {
  it('defaults to on and restores saved tabs and front tab path on reopen', () => {
    saveTabs(savedStrip);

    expect(shouldRestorePageTabs('u1')).toBe(true);
    expect(savedFrontTabPath('u1')).toBe('/market');
    const loaded = loadTabs('/dashboard', 'u1');
    expect(loaded.tabs.map((t) => t.path)).toEqual(['/dashboard', '/market']);
    expect(loaded.activeId).toBe('t2');
  });

  it('starts on the single entry tab on reopen when off, does not overwrite saved tabs, and persists once the user opens a tab', () => {
    saveTabs(savedStrip);
    setStorageUser('u2');
    saveTabs(savedStrip);
    setStorageUser('u1');

    setRestorePageTabs(false);

    // Reopen (empty sessionStorage): entry redirect skips old front tab; other user keeps default on.
    expect(shouldRestorePageTabs('u1')).toBe(false);
    expect(savedFrontTabPath('u1')).toBeNull();
    expect(shouldRestorePageTabs('u2')).toBe(true);
    expect(savedFrontTabPath('u2')).toBe('/market');

    render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );

    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard']);
    // Shared saved strip in localStorage must NOT be clobbered on reopen.
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);

    // Publishing the entry page's title must also leave the saved strip untouched.
    act(() => seen.actions!.publishTitle('Dashboard', '/dashboard'));
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);

    // Once the user opens a tab, normal persistence resumes and updates localStorage.
    act(() => seen.actions!.open('/settings'));
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard', '/settings']);
    const persistedAfterOpen = JSON.parse(localStorage.getItem('user:u1:app-page-tabs') ?? '{}');
    expect(persistedAfterOpen.tabs.map((t: { path: string }) => t.path)).toEqual(['/dashboard', '/settings']);

    // Selecting and closing tabs continue persisting normally after the guard is cleared.
    const firstId = seen.tabs!.tabs[0].id;
    act(() => seen.actions!.select(firstId));
    expect(seen.tabs?.activeId).toBe(firstId);
    const secondId = seen.tabs!.tabs[1].id;
    act(() => seen.actions!.close(secondId));
    const persistedAfterClose = JSON.parse(localStorage.getItem('user:u1:app-page-tabs') ?? '{}');
    expect(persistedAfterClose.tabs.map((t: { path: string }) => t.path)).toEqual(['/dashboard']);
  });

  it('does not overwrite shared saved tabs when an automatic route redirect changes the single reopen tab path', () => {
    saveTabs(savedStrip);
    setRestorePageTabs(false);

    render(
      <MemoryRouter initialEntries={['/knowledge']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );

    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/knowledge']);
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);

    // Automatic redirect (e.g. /knowledge -> /drive) keeps the same single tab id and leaves localStorage intact.
    act(() => {
      void seen.navigate!('/drive', { replace: true });
    });

    expect(seen.path).toBe('/drive');
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/drive']);
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);
  });

  it('stays in fresh-start single-tab mode across reload without overwriting saved tabs, then persists and restores after opening a tab', () => {
    saveTabs(savedStrip);
    setRestorePageTabs(false);

    // 1. Fresh reopen starts on single entry tab, records fresh-start id, and leaves localStorage untouched.
    const firstMount = render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );
    const firstTabId = seen.tabs?.tabs[0]?.id;
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard']);
    expect(userSessionStorage.getItem(FRESH_START_SESSION_KEY)).toBe(firstTabId);
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);

    // 2. Reload while still in fresh-start mode stays on a single tab and keeps savedStrip (with t2=/market) intact.
    firstMount.unmount();
    expect(savedFrontTabPath('u1')).toBeNull();

    const secondMount = render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );
    const reloadedTabId = seen.tabs?.tabs[0]?.id;
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard']);
    expect(userSessionStorage.getItem(FRESH_START_SESSION_KEY)).toBe(reloadedTabId);
    const untouched = JSON.parse(localStorage.getItem('user:u1:app-page-tabs') ?? '{}');
    expect(untouched.activeId).toBe('t2');
    expect(untouched.tabs.find((t: { id: string }) => t.id === 't2')?.path).toBe('/market');
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);

    // 3. Opening a new tab exits fresh-start mode: removes the session key and writes the new strip.
    act(() => seen.actions!.open('/settings'));
    expect(userSessionStorage.getItem(FRESH_START_SESSION_KEY)).toBeNull();
    const persisted = JSON.parse(localStorage.getItem('user:u1:app-page-tabs') ?? '{}');
    expect(persisted.tabs.map((t: { path: string }) => t.path)).toEqual(['/dashboard', '/settings']);

    // 4. Reloading after exiting fresh-start mode restores the saved strip.
    secondMount.unmount();
    expect(savedFrontTabPath('u1')).toBe('/settings');
    render(
      <MemoryRouter initialEntries={['/settings']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard', '/settings']);
  });

  it('keeps open tabs across a reload in the same browser tab even when reopen restore is off', () => {
    saveTabs(savedStrip);

    // Initial active session populates sessionStorage tab history.
    const firstMount = render(
      <MemoryRouter initialEntries={['/market']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );
    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard', '/market']);

    // User turns off reopen restore, then reloads the same browser tab (sessionStorage survives).
    setRestorePageTabs(false);
    firstMount.unmount();

    expect(savedFrontTabPath('u1')).toBe('/market');
    render(
      <MemoryRouter initialEntries={['/market']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );

    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard', '/market']);
    expect(seen.tabs?.activeId).toBe('t2');
  });

  it('reads the incoming account saved tabs on an in-tab account switch even when that account has reopen restore off', () => {
    const u2Strip = tabsRecord({
      activeId: 'o2',
      tabs: [
        { id: 'o1', path: '/dashboard', title: 'Dashboard' },
        { id: 'o2', path: '/orders', title: 'Orders' },
      ],
    });
    setStorageUser('u2');
    saveTabs(u2Strip);
    setRestorePageTabs(false);
    setStorageUser('u1');
    saveTabs(savedStrip);

    render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <PageTabsProvider>
          <TabsProbe />
        </PageTabsProvider>
      </MemoryRouter>,
    );

    // Switch account in the same browser tab to u2 (whose reopen restore preference is off).
    act(() => setStorageUser('u2'));

    expect(seen.tabs?.tabs.map((t) => t.path)).toEqual(['/dashboard', '/orders']);
    expect(seen.tabs?.activeId).toBe('o2');
    expect(seen.path).toBe('/orders');
  });

  it('keeps a fresh-start session fresh when the preference is re-enabled before any tab change', () => {
    saveTabs(savedStrip);
    setRestorePageTabs(false);
    const fresh = loadTabs('/dashboard', 'u1');
    expect(fresh.tabs).toHaveLength(1);
    expect(userSessionStorage.getItem(FRESH_START_SESSION_KEY)).not.toBeNull();

    setRestorePageTabs(true);
    const reloaded = loadTabs('/settings', 'u1');
    expect(reloaded.tabs).toHaveLength(1);
    saveTabs(tabsRecord(reloaded));
    expect(localStorage.getItem('user:u1:app-page-tabs')).toBe(savedStrip);
  });

  it('restores saved tabs again when re-enabled before reopen', () => {
    saveTabs(savedStrip);
    setRestorePageTabs(false);
    expect(savedFrontTabPath('u1')).toBeNull();

    setRestorePageTabs(true);
    expect(savedFrontTabPath('u1')).toBe('/market');
  });
});

describe('AppearancePanel restore page tabs toggle', () => {
  it('registers restorePageTabs in SETTINGS metadata under general', () => {
    expect(SETTINGS.restorePageTabs).toMatchObject({
      section: 'general',
      anchor: 'restore-page-tabs',
      feature: 'page_tabs',
    });
  });

  it('renders checked by default in Display, has tap-target, and persists toggles', () => {
    renderWithProviders(<AppearancePanel />);
    const toggle = screen.getByRole('switch', {
      name: /reopen tabs from last time|重新打开时恢复上次的标签页/i,
    });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(toggle).toHaveClass('tap-target');

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(shouldRestorePageTabs('u1')).toBe(false);

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(shouldRestorePageTabs('u1')).toBe(true);
  });

  it('stays visible when page_tabs is org-locked on', () => {
    h.features = [pageTabsFeature({ enabled: true, set_by_organization: true })];
    renderWithProviders(<AppearancePanel />);
    expect(
      screen.getByRole('switch', {
        name: /reopen tabs from last time|重新打开时恢复上次的标签页/i,
      }),
    ).toBeInTheDocument();
  });

  it('hides when page_tabs is off', () => {
    h.features = [pageTabsFeature({ enabled: false })];
    renderWithProviders(<AppearancePanel />);
    expect(
      screen.queryByRole('switch', {
        name: /reopen tabs from last time|重新打开时恢复上次的标签页/i,
      }),
    ).toBeNull();
  });

  it('hides on mobile layout even when page_tabs is enabled', () => {
    h.isMobile = true;
    renderWithProviders(<AppearancePanel />);
    expect(
      screen.queryByRole('switch', {
        name: /reopen tabs from last time|重新打开时恢复上次的标签页/i,
      }),
    ).toBeNull();
  });
});
