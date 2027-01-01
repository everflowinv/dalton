import { fireEvent, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ByokProvider, ProviderCatalogEntry } from '@/components/model/types';
import type { OAuthStatus, SubscriptionProvider } from '@/api/oauth';
import type { CapabilityState } from '@/hooks/useCapabilities';
import { renderWithProviders } from '@/test/utils';

const CATALOG: ProviderCatalogEntry[] = [
  {
    provider: 'openai',
    display_name: 'OpenAI',
    brand_key: 'openai',
    group: 'openai',
    group_display_name: 'OpenAI',
    category: 'closed_source',
    access_type: 'api_key',
    region: 'intl',
    base_url: 'https://api.openai.com/v1',
    byok_eligible: true,
  },
  {
    provider: 'anthropic',
    display_name: 'Anthropic',
    brand_key: 'anthropic',
    group: 'anthropic',
    group_display_name: 'Anthropic',
    category: 'closed_source',
    access_type: 'api_key',
    region: 'intl',
    base_url: 'https://api.anthropic.com',
    byok_eligible: true,
  },
];

const h = vi.hoisted(() => ({
  isDaltonAuth: true,
  nativeOAuthState: 'on' as CapabilityState,
  teamCreds: {
    isShared: true,
    canDisconnect: false,
    canManage: false,
    isPm: false,
    canInvite: false,
    callerTier: 'internal' as string | null,
    callerTierPending: false,
    callerTierError: false,
  },
  apiKeysProviders: [] as ByokProvider[],
  oauthByProvider: {} as Partial<Record<SubscriptionProvider, Partial<OAuthStatus>>>,
  oauthByScope: {} as Partial<Record<'personal' | 'team', Partial<Record<SubscriptionProvider, Partial<OAuthStatus>>>>>,
  usageByScope: {} as Partial<Record<'personal' | 'team', unknown>>,
}));

vi.mock('@/config/daltonAuth', () => ({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
  getIsDaltonAuth: () => h.isDaltonAuth,
}));

vi.mock('@/config/hostMode', () => ({
  isPlatformMode: false,
  HOST_MODE: 'oss',
  APP_ENTRY_PATH: '/',
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilityState: (id: string) => (id === 'native_oauth_sync' ? h.nativeOAuthState : 'off'),
    status: 'ready',
  }),
}));

vi.mock('@/hooks/useTeamCredentials', () => ({
  useTeamCredentials: () => h.teamCreds,
}));

vi.mock('@/hooks/useApiKeys', () => ({
  useApiKeys: () => ({
    apiKeys: { providers: h.apiKeysProviders, byok_enabled: true },
    isLoading: false,
    isError: false,
  }),
  useUpdateApiKeys: () => ({ mutateAsync: vi.fn(async () => ({})) }),
}));

vi.mock('@/api/oauth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/oauth')>();
  return {
    ...actual,
    getOAuthStatus: vi.fn(async (provider: SubscriptionProvider, scope?: 'personal' | 'team') => {
      const scoped = h.oauthByScope[scope ?? 'personal']?.[provider];
      const override = scoped ?? h.oauthByProvider[provider];
      return {
        connected: false,
        state: 'disconnected',
        account_id: null,
        email: null,
        plan_name: null,
        plan_type: null,
        expires_at: null,
        needs_reauth_at: null,
        last_error_code: null,
        ...override,
      } satisfies OAuthStatus;
    }),
    getSubscriptionUsage: vi.fn(async (_provider: SubscriptionProvider, scope?: 'personal' | 'team') => {
      const key = scope ?? 'personal';
      return (h.usageByScope[key] as Record<string, unknown> | null | undefined) ?? null;
    }),
  };
});

vi.mock('@/hooks/useModels', () => ({
  useModels: () => ({
    models: { provider_catalog: CATALOG, models: {} },
    isLoading: false,
  }),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({
    preferences: { model_preference: {}, other_preference: {} },
    isLoading: false,
    isLoaded: true,
    unread: false,
    retry: vi.fn(),
  }),
}));

vi.mock('@/hooks/useUpdatePreferences', () => ({
  PREFERENCE_MUTATION_KEY: ['user-preferences'],
  useUpdatePreferences: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(async () => ({})) }),
}));

vi.mock('@/hooks/useProviderModels', () => ({
  useAvailableModels: () => ({ data: { status: 'ok', ready: [], others: [], missing: [] }, isLoading: false }),
  useLocalProviderModels: () => ({ data: [], isLoading: false }),
  useRefreshAvailableModels: () => vi.fn(),
}));

vi.mock('@/hooks/useAllModels', () => ({
  useAllModels: () => ({
    models: {},
    rawModels: {},
    slotModels: {},
    metadata: {},
    payers: {},
    systemDefaults: null,
    customModels: [],
    validModelNames: new Set<string>(),
    catalogModelNames: new Set<string>(),
    isLoading: false,
    compactionProfiles: null,
    seriesCatalog: { series: [], byId: {}, byModel: {} },
    rawApiResponse: null,
  }),
}));

vi.mock('@/hooks/useFavoriteModels', () => ({
  useFavoriteModels: () => ({ models: [], add: vi.fn(), remove: vi.fn(), removeMany: vi.fn() }),
}));

vi.mock('@/hooks/useDefaultModelChange', () => ({
  useDefaultModelChange: () => ({
    question: null,
    draft: null,
    request: vi.fn(),
    clear: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSlotDefaultModels', () => ({
  useDefaultModel: () => '',
  useSlotDefaultModels: () => ({ default: null, background: null }),
}));

vi.mock('@/hooks/useTurnModels', () => ({
  useTurnDefaultModel: () => '',
}));

vi.mock('@/hooks/useClaudeCode', () => ({
  useClaudeCodeSetup: () => ({ setup: null, unread: false }),
  useClaudeCodeStatus: () => ({ enabled: false, runsHere: false, state: 'off', email: null, plan: null }),
}));

vi.mock('@/hooks/useClaudeCodeCustody', () => ({
  useClaudeCodeCustody: () => ({ custody: null, isLoading: false, unread: false }),
}));

vi.mock('@/hooks/useWorkspaceClaudeCode', () => ({
  useWorkspaceClaudeCode: () => ({ known: true, computerId: null }),
}));

vi.mock('@/hooks/useClaudeCodeSteps', () => ({
  stepsMissing: () => false,
  useClaudeCodeSteps: () => ({ status: 'none' }),
}));

vi.mock('@/hooks/useClaudeCodePlan', () => ({
  usePlanClock: () => ({ locale: 'en-US', zone: 'UTC', now: Date.now() }),
}));

vi.mock('@/components/modelAccess/tokenLine', () => ({
  linkedSheetAction: () => null,
  useClaudeCodeTokenRows: () => [],
}));

vi.mock('@/hooks/useAccount', () => ({
  useAccount: () => ({ policy: null }),
}));

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: { access_tier: 1 }, isLoading: false }),
}));

import { ModelAccessSection } from '../../ModelAccessSection';
import { ModelsPanel } from '../../ModelsPanel';

describe('Personal model access (3b)', () => {
  beforeEach(() => {
    h.isDaltonAuth = true;
    h.nativeOAuthState = 'on';
    h.teamCreds = {
      isShared: true,
      canDisconnect: false,
      canManage: false,
      isPm: false,
      canInvite: false,
      callerTier: 'internal',
      callerTierPending: false,
      callerTierError: false,
    };
    h.apiKeysProviders = [];
    h.oauthByProvider = {};
    h.oauthByScope = {};
    h.usageByScope = {};
  });

  it('keeps a personal_needs_reauth team-fallback row in personal view with Personal badge, fallback notice, and reconnect action while hiding pure team rows', async () => {
    h.apiKeysProviders = [
      {
        provider: 'openai',
        display_name: 'OpenAI',
        access_type: 'api_key',
        brand_key: 'openai',
        has_key: true,
        masked_key: 'sk-...1111',
        base_url: null,
      },
      {
        provider: 'anthropic',
        display_name: 'Anthropic',
        access_type: 'api_key',
        brand_key: 'anthropic',
        has_key: true,
        masked_key: null,
        base_url: null,
        source: 'team',
      },
    ];
    // Same provider (codex-oauth): personal expired while team same provider is healthy
    h.oauthByProvider = {
      'codex-oauth': {
        connected: true,
        state: 'connected',
        source: 'team',
        personal_needs_reauth: true,
        email: 'team-secret@example.com',
        plan_type: 'team',
      },
      'claude-oauth': {
        connected: true,
        state: 'connected',
        source: 'team',
      },
    };

    renderWithProviders(<ModelAccessSection scope="personal" />);

    await waitFor(() => {
      expect(screen.getByText('ChatGPT')).toBeInTheDocument();
    });
    expect(screen.getByText('OpenAI')).toBeInTheDocument();
    // Team-sourced rows without personal_needs_reauth stay out of the member's personal list
    expect(screen.queryByText('Anthropic')).toBeNull();
    expect(screen.queryByText('Claude')).toBeNull();
    // Team account email is stripped on the projected personal reauth row
    expect(screen.queryByText(/team-secret@example\.com/)).toBeNull();
    // Both personal rows carry the upstream TagBadge ("Personal") in a wrappable container
    const badges = screen.getAllByText('Personal');
    expect(badges).toHaveLength(2);
    expect(badges[0].parentElement?.className).toContain('break-words');
    expect(badges[0].parentElement?.parentElement?.className).toContain('flex-wrap');
    // Personal subscription falling back to team shows the fallback notice + Reconnect button
    expect(screen.getByText('Reconnection needed; using the team credential for now.')).toBeInTheDocument();
    const reconnectBtn = screen.getByRole('button', { name: 'Reconnect' });
    expect(reconnectBtn).toBeInTheDocument();
    // Clicking Reconnect opens upstream reconnect flow (not blocked as team-managed)
    fireEvent.click(reconnectBtn);
    expect(screen.getByText(/This sign-in stopped working/i)).toBeInTheDocument();
    expect(screen.queryByText(/managed by the administrator/i)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Close/i }));

    // Member can open Add API key, see the tap-target personal custom endpoint link, and open KeySheet
    fireEvent.click(screen.getByRole('button', { name: /Add API key/i }));
    const customBtn = screen.getByRole('button', { name: /Add personal custom endpoint \(only you\)/i });
    expect(customBtn).toHaveClass('tap-target');
    fireEvent.click(screen.getByText('Anthropic'));
    expect(screen.queryByText(/managed by the administrator/i)).toBeNull();
    expect(screen.getByRole('button', { name: 'Save key' })).toBeInTheDocument();
  });

  it('shows only upstream reconnect state without team-fallback wording when personal subscription needs reauth and no team fallback exists', async () => {
    // Same provider (codex-oauth): personal expired and team has no healthy codex-oauth
    h.oauthByProvider = {
      'codex-oauth': {
        connected: true,
        state: 'needs_reauth',
        email: 'member@example.com',
        plan_type: 'plus',
      },
    };

    renderWithProviders(<ModelAccessSection scope="personal" />);

    await waitFor(() => {
      expect(screen.getByText('ChatGPT')).toBeInTheDocument();
    });
    expect(screen.getByText('Personal')).toBeInTheDocument();
    expect(screen.getByText('Needs sign-in')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reconnect' })).toBeInTheDocument();
    // Must NOT claim team fallback when team has no usable subscription
    expect(screen.queryByText('Reconnection needed; using the team credential for now.')).toBeNull();
  });

  it('shows the single-sentence empty state when a member has no personal rows (even if team credentials exist)', async () => {
    h.apiKeysProviders = [
      {
        provider: 'anthropic',
        display_name: 'Anthropic',
        access_type: 'api_key',
        brand_key: 'anthropic',
        has_key: true,
        masked_key: null,
        base_url: null,
        source: 'team',
      },
    ];
    h.oauthByProvider = {
      'codex-oauth': { connected: true, state: 'connected', source: 'team' },
    };

    renderWithProviders(<ModelAccessSection scope="personal" />);

    await waitFor(() => {
      expect(screen.getByText('Connect your own credentials to use them first.')).toBeInTheDocument();
    });
    expect(screen.queryByText('Anthropic')).toBeNull();
    expect(screen.queryByText('ChatGPT')).toBeNull();
    expect(screen.queryByText(/managed by the administrator/i)).toBeNull();
    expect(screen.getByRole('button', { name: /Connect a subscription/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Add API key/i })).toBeInTheDocument();
  });

  it('omits Subscriptions group and uses personalKeysOnlyDesc when native_oauth_sync is off, vs personalDesc when on', async () => {
    h.nativeOAuthState = 'off';
    const { unmount } = renderWithProviders(<ModelsPanel />);

    expect(screen.getByText('Personal model access')).toBeInTheDocument();
    expect(
      screen.getByText('Connect your own API keys to use them first for those providers.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Subscriptions$/i)).toBeNull();
    expect(screen.queryByRole('button', { name: /Connect a subscription/i })).toBeNull();
    expect(screen.getByRole('button', { name: /Add API key/i })).toBeInTheDocument();
    unmount();

    h.nativeOAuthState = 'on';
    renderWithProviders(<ModelsPanel />);
    expect(
      screen.getByText('Connect your own subscriptions or API keys to use them first for those providers.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Connect a subscription/i })).toBeInTheDocument();
  });

  it('hides the custom endpoint link in scope="team" Add API key picker', () => {
    h.teamCreds = {
      ...h.teamCreds,
      canDisconnect: true,
      canManage: true,
      isPm: true,
      callerTier: 'admin',
    };
    renderWithProviders(<ModelAccessSection scope="team" />);
    fireEvent.click(screen.getByRole('button', { name: /Add API key/i }));
    expect(screen.queryByRole('button', { name: /Add your own endpoint/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /Add personal custom endpoint/i })).toBeNull();
  });

  it('preserves upstream layout in single-user mode (scope="all")', () => {
    h.isDaltonAuth = false;
    h.teamCreds = {
      isShared: false,
      canDisconnect: true,
      canManage: true,
      isPm: true,
      canInvite: false,
      callerTier: null,
      callerTierPending: false,
      callerTierError: false,
    };
    h.apiKeysProviders = [
      {
        provider: 'openai',
        display_name: 'OpenAI',
        access_type: 'api_key',
        brand_key: 'openai',
        has_key: true,
        masked_key: 'sk-...1111',
        base_url: null,
      },
    ];

    renderWithProviders(<ModelAccessSection scope="all" />);

    expect(screen.getByText(/How this account reaches its models/i)).toBeInTheDocument();
    expect(screen.getByText('OpenAI')).toBeInTheDocument();
    expect(screen.getByText('Local servers')).toBeInTheDocument();
    expect(screen.queryByText('Personal')).toBeNull();
    expect(screen.queryByText('Connect your own credentials to use them first.')).toBeNull();
    // Single-user mode keeps upstream custom endpoint wording
    fireEvent.click(screen.getByRole('button', { name: /Add API key/i }));
    expect(screen.getByRole('button', { name: /Add your own endpoint/i })).toBeInTheDocument();
  });

  it('shows team usage on team page and personal usage on personal page when admin has both accounts', async () => {
    h.teamCreds = {
      ...h.teamCreds,
      canDisconnect: true,
      canManage: true,
      isPm: true,
      callerTier: 'admin',
    };
    h.oauthByScope = {
      personal: {
        'codex-oauth': { connected: true, state: 'connected', account_id: 'acct-personal', email: 'me@example.com' },
      },
      team: {
        'codex-oauth': { connected: true, state: 'connected', account_id: 'acct-team', email: 'team@example.com' },
      },
    };
    h.usageByScope = {
      personal: {
        account_id: 'acct-personal',
        five_hour: { used: 0.17, resets_at: '2099-01-01T00:00:00Z' },
        seven_day: null,
        limits: [],
        observed_at: '2027-01-01T00:00:00Z',
      },
      team: {
        account_id: null,
        five_hour: { used: 0.83, resets_at: '2099-01-01T00:00:00Z' },
        seven_day: null,
        limits: [],
        observed_at: '2027-01-01T00:00:00Z',
      },
    };

    const { unmount } = renderWithProviders(<ModelAccessSection scope="personal" />);
    await waitFor(() => expect(screen.getAllByText(/17%/).length).toBeGreaterThan(0));
    expect(screen.queryByText(/83%/)).toBeNull();
    unmount();

    renderWithProviders(<ModelAccessSection scope="team" />);
    await waitFor(() => expect(screen.getAllByText(/83%/).length).toBeGreaterThan(0));
    expect(screen.queryByText(/17%/)).toBeNull();
  });

  it('hides the usage header on personal page when admin has only a team codex-oauth account', async () => {
    h.teamCreds = {
      ...h.teamCreds,
      canDisconnect: true,
      canManage: true,
      isPm: true,
      callerTier: 'admin',
    };
    h.oauthByProvider = {
      'codex-oauth': { connected: true, state: 'connected', account_id: 'acct-team', source: 'team' },
    };
    h.usageByScope = {
      personal: {
        account_id: null,
        five_hour: { used: 0.61, resets_at: '2099-01-01T00:00:00Z' },
        seven_day: null,
        limits: [],
        observed_at: '2027-01-01T00:00:00Z',
      },
    };

    renderWithProviders(<ModelAccessSection scope="personal" />);
    await waitFor(() => {
      expect(screen.getByText('Connect your own credentials to use them first.')).toBeInTheDocument();
    });
    expect(screen.queryByText('ChatGPT')).toBeNull();
    expect(screen.queryByText(/61%/)).toBeNull();
    expect(screen.queryByText(/^Account$/i)).toBeNull();
  });
});
