import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { CapabilityId } from '@/hooks/useCapabilities';

const state = vi.hoisted(() => ({
  callerTier: 'admin' as 'admin' | 'internal' | 'external',
  capabilitiesLoading: true,
  capabilities: new Set<CapabilityId>(),
  hasPersonalIntegrations: false,
}));

vi.mock('@/config/hostMode', () => ({ isPlatformMode: false }));
vi.mock('@/config/brand', () => ({
  BRAND_NAME: 'Dalton',
  BRAND_MARK: 'langalpha',
  DALTON_PROFILE: 'core',
  isCoreProfileBuild: true,
  isDaltonBuild: true,
}));
vi.mock('@/config/daltonAuth', () => ({
  DALTON_AUTH_MODE: 'local',
  isDaltonAuth: true,
  isDaltonLocalAuth: true,
  isDaltonSupabaseAuth: false,
}));
vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({
    user: { id: 'u-1', email: 'u@example.com', name: 'User', onboarding_completed: true },
    isLoading: false,
  }),
}));
vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({ preferences: {}, isLoading: false, isLoaded: true }),
}));
vi.mock('@/hooks/useServerPacks', () => ({
  useServerPacks: () => new Set<string>(),
}));
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'core' as const,
      capabilities: state.capabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(state.capabilities, req),
      capabilityState: () => (state.capabilitiesLoading ? ('unknown' as const) : ('off' as const)),
      status: state.capabilitiesLoading ? ('loading' as const) : ('ready' as const),
      retry: () => {},
      brandName: 'Dalton',
      fingerprint: null,
      tickerLogosEnabled: false,
      marketEnabled: true,
      artifactCommentsEnabled: true,
      isLoading: state.capabilitiesLoading,
      isLoaded: !state.capabilitiesLoading,
      isCoreBuild: true,
      isEverflowBuild: false,
    }),
  };
});
vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const isAdmin = state.callerTier === 'admin';
    const isInternal = isAdmin || state.callerTier === 'internal';
    const snap = {
      tier: state.callerTier,
      status: 'ready' as const,
      authMode: 'local' as const,
      isPlatform: false,
      isKnown: true,
      isConfirming: false,
      isMultiUserAuth: true,
      isSingleUserOss: false,
      isAdmin,
      isInternal,
      isExternal: state.callerTier === 'external',
      canActAsOwner: isInternal,
      canPublishPublic: isAdmin,
      canInvite: isInternal,
      isTeamCredentialsShared: false,
      canManageCredentials: isAdmin,
      isPm: isAdmin,
      colleagueSharingEnabled: false,
    };
    return { ...snap, getLatestIdentity: () => snap, isConfirmingNow: () => false, revalidate: vi.fn(async () => undefined) };
  },
}));
vi.mock('@/lib/dalton/personalIntegrationsApi', () => ({
  useHasPersonalIntegrations: () => state.hasPersonalIntegrations,
}));
vi.mock('@/pages/Settings/panels/AccountPanel', () => ({
  AccountPanel: () => <div data-testid="panel-account">account</div>,
}));
vi.mock('@/pages/Settings/panels/GeneralPanel', () => ({
  GeneralPanel: () => <div data-testid="panel-general">general</div>,
}));
vi.mock('@/pages/Settings/panels/IntegrationsPanel', () => ({
  IntegrationsPanel: () => <div data-testid="panel-integrations">integrations</div>,
}));
vi.mock('@/pages/Settings/panels/dalton/DaltonTeamOpsPanel', () => ({
  DaltonTeamOpsPanel: () => <div data-testid="panel-team-ops">teamOps</div>,
}));
vi.mock('@/pages/ChatAgent/components/ComputersDialogHost', () => ({
  default: () => null,
}));
vi.mock('@/pages/ChatAgent/hooks/computerPanelStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/hooks/computerPanelStore')>();
  return { ...actual, useCloseComputersOnLeave: () => undefined };
});

import i18n from '@/i18n';
import { SECTIONS } from '../../../sections';
import Settings from '../../../Settings';

function renderSettings(url: string) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[url]}>
        <Settings />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  state.callerTier = 'admin';
  state.capabilitiesLoading = true;
  state.capabilities = new Set<CapabilityId>();
  state.hasPersonalIntegrations = false;
});

describe('Settings: per-section capability loading wait', () => {
  it('renders non-capability-dependent sections immediately while capabilities are loading', () => {
    const { unmount } = renderSettings('/settings?tab=account');
    expect(screen.getByTestId('panel-account')).toBeInTheDocument();
    unmount();

    renderSettings('/settings?tab=general');
    expect(screen.getByTestId('panel-general')).toBeInTheDocument();
  });

  it('keeps skeleton while capabilities are loading on capability-dependent integrations section', () => {
    renderSettings('/settings?tab=integrations');
    expect(screen.queryByTestId('panel-integrations')).toBeNull();
    expect(screen.queryByTestId('panel-account')).toBeNull();
    expect(document.querySelector('.settings-content')).toBeNull();
  });

  it('keeps skeleton on teamChannels for internal member while capabilities are loading, but renders for admin', () => {
    state.callerTier = 'internal';
    const { unmount } = renderSettings('/settings?tab=teamChannels');
    expect(screen.queryByTestId('panel-team-ops')).toBeNull();
    expect(document.querySelector('.settings-content')).toBeNull();
    unmount();

    state.callerTier = 'admin';
    renderSettings('/settings?tab=teamChannels');
    expect(screen.getByTestId('panel-team-ops')).toBeInTheDocument();
  });

  it('keeps skeleton on deep-link fallback /settings?tab=integrations#computers until capabilities resolve', () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const ui = () => (
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/settings?tab=integrations#computers']}>
          <Settings />
        </MemoryRouter>
      </QueryClientProvider>
    );

    const { rerender } = render(ui());
    expect(screen.queryByTestId('panel-integrations')).toBeNull();
    expect(screen.queryByTestId('panel-account')).toBeNull();
    expect(document.querySelector('.settings-content')).toBeNull();
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(
      i18n.t(SECTIONS.integrations.labelKey),
    );

    state.capabilitiesLoading = false;
    state.capabilities = new Set<CapabilityId>(['channel_feishu']);
    rerender(ui());

    expect(screen.getByTestId('panel-integrations')).toBeInTheDocument();
  });
});
