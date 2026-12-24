import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { Route, Routes } from 'react-router';
import { renderWithProviders } from '@/test/utils';
import { ThemeProvider } from '@/contexts/ThemeContext';
import { shouldUnmountShareView } from '@/lib/dalton/shareFileGuard';
import { resolveShareRedirect } from '@/lib/dalton/shareRedirect';

const mockUseShareMetadata = vi.fn();

vi.mock('@/pages/SharedChat/useShareMetadata', () => ({
  useShareMetadata: (...args: unknown[]) => mockUseShareMetadata(...args),
}));

import SharePage from '@/pages/SharedChat/SharePage';

function metaResult(data: unknown, overrides: Record<string, unknown> = {}) {
  return {
    data,
    dataUpdatedAt: 1,
    isFetching: false,
    refused: null,
    paused: false,
    failed: false,
    refetch: vi.fn(),
    ...overrides,
  };
}

describe('resolveShareRedirect', () => {
  it('waits while fetching so stale cached redirects do not bounce', () => {
    expect(
      resolveShareRedirect({
        data: { kind: 'file', redirect_to: '/monitors/daily-brief' },
        isFetching: true,
        target: 'monitor',
      }),
    ).toEqual({ state: 'wait' });
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/a/code123' },
        isFetching: true,
        target: 'share',
        hasFullPayload: false,
      }),
    ).toEqual({ state: 'wait' });
  });

  it('enforces target-specific in-app prefixes', () => {
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/monitors/daily-brief' },
        isFetching: false,
        target: 'monitor',
      }),
    ).toEqual({ state: 'redirect', to: '/monitors/daily-brief' });
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/m/public-brief' },
        isFetching: false,
        target: 'monitor',
      }),
    ).toEqual({ state: 'redirect', to: '/m/public-brief' });
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/a/wrong-target' },
        isFetching: false,
        target: 'monitor',
      }),
    ).toEqual({ state: 'invalid' });
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/chat/ws-1' },
        isFetching: false,
        target: 'monitor',
      }),
    ).toEqual({ state: 'invalid' });

    expect(
      resolveShareRedirect({
        data: { redirect_to: '/a/code123' },
        isFetching: false,
        target: 'share',
        hasFullPayload: false,
      }),
    ).toEqual({ state: 'redirect', to: '/a/code123' });
    expect(
      resolveShareRedirect({
        data: { redirect_to: '/monitors/wrong-target' },
        isFetching: false,
        target: 'share',
        hasFullPayload: false,
      }),
    ).toEqual({ state: 'invalid' });
  });

  it('unmounts redirect-only cached file entries on 404', () => {
    expect(
      shouldUnmountShareView({ kind: 'file', redirect_to: '/monitors/old' }, true),
    ).toBe(true);
  });
});

describe('SharePage redirect_to handling', () => {
  beforeEach(() => {
    mockUseShareMetadata.mockReset();
  });

  it('navigates to safe in-app /monitors/<slug> once fresh metadata finishes fetching', async () => {
    mockUseShareMetadata.mockReturnValue(
      metaResult(
        {
          kind: 'file',
          artifact_id: 'art-1',
          redirect_to: '/monitors/daily-brief',
        },
        { isFetching: true },
      ),
    );

    const { rerender } = renderWithProviders(
      <ThemeProvider>
        <Routes>
          <Route path="/a/:shareToken" element={<SharePage />} />
          <Route path="/monitors/:slug" element={<div data-testid="monitor-dest">Monitor Page</div>} />
        </Routes>
      </ThemeProvider>,
      { route: '/a/code1234' },
    );

    // Must wait while refetching stale cached redirect
    expect(screen.queryByTestId('monitor-dest')).toBeNull();

    // Once settled with redirect_to, navigate
    mockUseShareMetadata.mockReturnValue(
      metaResult({
        kind: 'file',
        artifact_id: 'art-1',
        redirect_to: '/monitors/daily-brief',
      }),
    );
    rerender(
      <ThemeProvider>
        <Routes>
          <Route path="/a/:shareToken" element={<SharePage />} />
          <Route path="/monitors/:slug" element={<div data-testid="monitor-dest">Monitor Page</div>} />
        </Routes>
      </ThemeProvider>,
    );
    expect(await screen.findByTestId('monitor-dest')).toBeInTheDocument();
  });

  it('shows unavailable when refreshed cached redirect returns 404 or disallowed target', async () => {
    mockUseShareMetadata.mockReturnValue(
      metaResult(
        {
          kind: 'file',
          artifact_id: 'art-404',
          redirect_to: '/monitors/gone',
        },
        { refused: 'gone' },
      ),
    );
    const v404 = renderWithProviders(
      <ThemeProvider>
        <Routes>
          <Route path="/a/:shareToken" element={<SharePage />} />
          <Route path="/monitors/:slug" element={<div data-testid="monitor-dest">Monitor Page</div>} />
        </Routes>
      </ThemeProvider>,
      { route: '/a/gone1' },
    );
    expect(screen.queryByTestId('monitor-dest')).toBeNull();
    expect(await screen.findByText(/link/i)).toBeInTheDocument();
    v404.unmount();

    mockUseShareMetadata.mockReturnValue(
      metaResult({
        kind: 'file',
        artifact_id: 'art-2',
        redirect_to: 'https://evil.example/phish',
      }),
    );
    const vExt = renderWithProviders(
      <ThemeProvider>
        <Routes>
          <Route path="/a/:shareToken" element={<SharePage />} />
        </Routes>
      </ThemeProvider>,
      { route: '/a/badext1' },
    );
    expect(await screen.findByText(/link/i)).toBeInTheDocument();
    vExt.unmount();

    mockUseShareMetadata.mockReturnValue(
      metaResult({
        kind: 'file',
        artifact_id: 'art-3',
        redirect_to: '//evil.example/phish',
      }),
    );
    renderWithProviders(
      <ThemeProvider>
        <Routes>
          <Route path="/a/:shareToken" element={<SharePage />} />
        </Routes>
      </ThemeProvider>,
      { route: '/a/badrel1' },
    );
    expect(await screen.findByText(/link/i)).toBeInTheDocument();
  });
});
