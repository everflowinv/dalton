import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import i18n from '@/i18n';
import type { CapabilityId } from '@/hooks/useCapabilities';
import type {
  PersonalIntegrationConnection,
  PersonalIntegrationConnectorInfo,
  PersonalIntegrationPurgeLedger,
} from '@/lib/dalton/personalIntegrationsApi';
import { PersonalIntegrationsCard } from '../PersonalIntegrationsCard';

const h = vi.hoisted(() => ({
  profile: 'everflow' as 'everflow' | 'core',
  capabilities: new Set<CapabilityId>(['google_calendar', 'feishu_calendar']),
  desktopShell: false,
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiDelete: vi.fn(),
  apiPatch: vi.fn(),
}));

vi.mock('@/lib/desktop', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/desktop')>();
  return {
    ...actual,
    isDesktopShell: () => h.desktopShell,
  };
});

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: h.profile,
      capabilities: h.capabilities,
      hasCapability: (req: CapabilityId | readonly CapabilityId[] | null | undefined) => {
        if (!req) return true;
        if (typeof req === 'string') return h.capabilities.has(req);
        return req.some((c) => h.capabilities.has(c));
      },
      brandName: 'Dalton',
      fingerprint: 'fp-1',
      tickerLogosEnabled: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: h.profile === 'core',
      isEverflowBuild: h.profile === 'everflow',
    }),
  };
});

// Mock strictly at the HTTP client boundary so real personalIntegrationsApi functions,
// real usePersonalIntegrationsQuery React Query hook, rendering, and disconnect flows all run together.
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: (...args: unknown[]) => h.apiGet(...args),
      post: (...args: unknown[]) => h.apiPost(...args),
      delete: (...args: unknown[]) => h.apiDelete(...args),
      patch: (...args: unknown[]) => h.apiPatch(...args),
    },
  };
});

function makeConnector(
  provider: 'google' | 'feishu',
  service: 'calendar' | 'mail',
  overrides: Partial<PersonalIntegrationConnectorInfo> = {},
): PersonalIntegrationConnectorInfo {
  return {
    provider,
    service,
    capability_id:
      provider === 'google'
        ? service === 'calendar'
          ? 'google_calendar'
          : 'google_gmail'
        : service === 'calendar'
          ? 'feishu_calendar'
          : 'feishu_mail',
    batch: service === 'calendar' ? 1 : provider === 'feishu' ? 2 : 3,
    enabled: true,
    ready: true,
    credentials_ready: true,
    callback_url: `https://dalton.example.com/api/v1/dalton/integrations/${provider}/callback`,
    events_url:
      provider === 'feishu'
        ? 'https://dalton.example.com/api/v1/dalton/integrations/feishu/events'
        : null,
    ...overrides,
  };
}

function makeConnection(
  provider: 'google' | 'feishu',
  service: 'calendar' | 'mail',
  overrides: Partial<PersonalIntegrationConnection> = {},
): PersonalIntegrationConnection {
  return {
    provider,
    service,
    provider_account_id: `acct-${provider}`,
    provider_email: provider === 'google' ? 'alice@gmail.com' : 'alice@feishu.cn',
    granted_scopes:
      provider === 'google'
        ? [
            'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
            'https://www.googleapis.com/auth/calendar.events',
          ]
        : ['offline_access', 'calendar:calendar:readonly'],
    status: 'connected',
    auth_epoch: 1,
    authorized_at: '2026-11-27T10:00:00Z',
    expires_at: '2026-11-27T11:00:00Z',
    last_refresh_at: '2026-11-27T10:30:00Z',
    needs_reauth_at: null,
    last_error_code: null,
    client_rotated: false,
    preferences: {},
    updated_at: '2026-11-27T10:30:00Z',
    ...overrides,
  };
}

function expectedCredentialsNotReady(): string {
  const path = `${i18n.t('settings:group.team')} → ${i18n.t('settings:section.deploymentCredentials')}`;
  return i18n.t('daltonIntegrations:meta.credentialsNotReady', { path });
}

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <PersonalIntegrationsCard />
    </QueryClientProvider>,
  );
}

describe('PersonalIntegrationsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.desktopShell = false;
    window.history.replaceState(null, '', '/settings?tab=integrations');
  });

  afterEach(async () => {
    vi.useRealTimers();
    await i18n.changeLanguage('en-US');
    window.history.replaceState(null, '', '/settings?tab=integrations');
  });

  it('renders health statuses, missing-scope reauth hint, and retryable remote revoke button', async () => {
    const purge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'old-sub',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'failed_retryable',
      retry_count: 1,
      next_retry_at: null,
      last_remote_error: '503',
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:01:00Z',
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar', { credentials_ready: false, ready: false }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            status: 'needs_reauth',
            last_error_code: 'missing_required_scopes',
          }),
        ],
        active_purges: [purge],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: { purge: { ...purge, remote_revoke_status: 'succeeded' } },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    expect(screen.getByText(i18n.t('daltonIntegrations:status.needsReauth'))).toBeInTheDocument();
    expect(
      screen.getByText(i18n.t('daltonIntegrations:meta.reauthMissingCalendarScope')),
    ).toBeInTheDocument();
    expect(
      screen.getByText(i18n.t('daltonIntegrations:status.credentialsRequired')),
    ).toBeInTheDocument();
    expect(
      screen.getByText(expectedCredentialsNotReady()),
    ).toBeInTheDocument();
    expect(screen.getByText(i18n.t('daltonIntegrations:footer.privacyPolicy'))).toHaveAttribute(
      'href',
      '/help/everflow/privacy/',
    );

    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:purge.retryButton') }),
    );
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/purges/purge-1/retry-revoke',
      ),
    );
  });

  it('handles pre-redirect and post-callback 409 account switch confirmation dialog', async () => {
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=account_switch_confirmation_required&provider=google&service=calendar#confirmation_token=ctok-99',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost
      .mockRejectedValueOnce(
        new ApiError('conflict', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: {
            code: 'account_switch_confirmation_required',
            provider: 'google',
            service: 'calendar',
            previous_account_email: 'old@gmail.com',
            new_account_email: 'new@gmail.com',
          },
        }),
      )
      .mockResolvedValueOnce({
        data: {
          status: 'connected',
          provider: 'google',
          service: 'calendar',
          connection: makeConnection('google', 'calendar', { provider_email: 'new@gmail.com' }),
        },
      });

    renderCard();

    const dialog = await screen.findByTestId('confirm-account-switch-dialog');
    expect(dialog).toBeInTheDocument();
    expect(screen.getByText(/old@gmail.com/)).toBeInTheDocument();
    expect(screen.getByText(/new@gmail.com/)).toBeInTheDocument();
    expect(window.location.hash).not.toContain('ctok-99');

    fireEvent.click(
      within(dialog).getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.confirmSwitch.confirm'),
      }),
    );
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenLastCalledWith('/api/v1/dalton/integrations/confirm', {
        confirmation_token: 'ctok-99',
        confirm_account_switch: true,
        cancel: false,
      }),
    );
  });

  it('shows disconnect options for historical connections after capability is disabled in Core', async () => {
    h.profile = 'core';
    h.capabilities = new Set<CapabilityId>(['company_wiki']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar', { enabled: false, ready: false })],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        local_purge_status: 'completed',
        provider: 'google',
        service: 'calendar',
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('daltonIntegrations:badges.historical')),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(i18n.t('daltonIntegrations:footer.privacyPolicy')),
    ).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.disconnect') }),
    );
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.remoteRevoke'),
      }),
    );
    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/google/calendar?mode=remote_if_sole',
      ),
    );
    expect(await screen.findByTestId('personal-integrations-banner')).toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleServiceCompleted'),
    );
  });

  it('shows Gmail partial grant badge and pre-switch warning modal', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
        connections: [
          makeConnection('google', 'calendar'),
          makeConnection('google', 'mail', {
            granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'switch_account',
        expires_in: 600,
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('daltonIntegrations:badges.readOnlyGrant')),
    ).toBeInTheDocument();
    const switchBtns = screen.getAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.switchAccount'),
    });
    fireEvent.click(switchBtns[0]);
    expect(await screen.findByTestId('pre-account-switch-dialog')).toBeInTheDocument();
    expect(
      screen.getByText(i18n.t('settings:dalton.personalIntegrations.preSwitch.body')),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.preSwitch.continue'),
      }),
    );
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });

  it('disables connect button using backend ready (including callback/encryption readiness)', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { credentials_ready: true, ready: false }),
          makeConnector('feishu', 'calendar', { credentials_ready: true, ready: true }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    expect(googleRow).toHaveTextContent(i18n.t('daltonIntegrations:status.setupRequired'));
    expect(googleRow).toHaveTextContent(i18n.t('daltonIntegrations:meta.envNotReady'));
    const googleConnectBtn = googleRow.querySelector('button');
    expect(googleConnectBtn).toBeDisabled();

    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');
    const feishuConnectBtn = feishuRow.querySelector('button');
    expect(feishuConnectBtn).not.toBeDisabled();
  });

  it('reports running purge progress accurately when Feishu disconnect returns local_purge_status=running', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [makeConnection('feishu', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        local_purge_status: 'running',
        provider: 'feishu',
        service: 'calendar',
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.feishuCalendar')),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.disconnect') }),
    );
    const dialog = await screen.findByTestId('disconnect-integration-dialog');
    fireEvent.click(
      within(dialog).getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.confirm'),
      }),
    );

    const banner = await screen.findByTestId('personal-integrations-banner');
    expect(banner).toHaveTextContent(i18n.t('daltonIntegrations:disconnectBanner.feishuRunning'));
    expect(banner).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.feishuCompleted'),
    );
  });

  it('uses purge.provider label (飞书 vs Google) for purge progress and polls while purge is active', async () => {
    const feishuPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-feishu-1',
      provider: 'feishu',
      service: 'calendar',
      provider_account_id: 'ou_feishu_1',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'not_applicable',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [feishuPurge],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const progress = await screen.findByTestId('personal-integration-purge-purge-feishu-1');
    const feishuProvider = i18n.t('daltonIntegrations:providers.feishu');
    const calendarShort = i18n.t('daltonIntegrations:services.calendarShort');
    const runningSuffix = i18n.t('daltonIntegrations:purge.statusRunningLocal', {
      provider: feishuProvider,
    });
    expect(progress).toHaveTextContent(`${feishuProvider} · ${calendarShort}${runningSuffix}`);
    expect(progress).not.toHaveTextContent(i18n.t('daltonIntegrations:providers.google'));
  });

  it('disconnectAllGoogleMutation reflects backend purges running/retryable status instead of hardcoding completed', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
        connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-1',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'running',
            remote_revoke_status: 'failed_retryable',
          },
          {
            purge_id: 'p-2',
            provider: 'google',
            service: 'mail',
            local_purge_status: 'completed',
            remote_revoke_status: 'succeeded',
          },
        ],
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.disconnect'),
    });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.allGoogle'),
      }),
    );

    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/google?mode=remote_if_sole',
      ),
    );
    const banner = await screen.findByTestId('personal-integrations-banner');
    expect(banner).toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleAllRunningLocal'),
    );
    expect(banner).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleAllCompleted'),
    );
  });

  it('auto-refreshes open Settings page while active purge is running and stops once completed', async () => {
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-poll-1',
      provider: 'feishu',
      service: 'calendar',
      provider_account_id: 'ou_feishu_2',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'not_applicable',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };

    const { hasPendingPersonalIntegrationWork } = await import(
      '@/lib/dalton/personalIntegrationsApi'
    );
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [],
        active_purges: [runningPurge],
        has_personal_integrations: true,
      }),
    ).toBe(true);
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [],
        active_purges: [{ ...runningPurge, local_purge_status: 'completed' }],
        has_personal_integrations: true,
      }),
    ).toBe(false);
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [makeConnection('google', 'calendar', { status: 'revoked_purging' })],
        active_purges: [],
        has_personal_integrations: true,
      }),
    ).toBe(true);
  });

  it('updates top banner automatically from running/revoking to completed as polled purge records finish', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-all-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };
    const revokingPurge: PersonalIntegrationPurgeLedger = {
      ...runningPurge,
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      local_completed_at: '2026-11-27T10:00:05Z',
    };

    h.apiGet
      // Initial mount
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
          active_purges: [],
          has_personal_integrations: true,
        },
      })
      // Post-disconnect refetch #1: local purge still running
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [runningPurge],
          has_personal_integrations: true,
        },
      })
      // Refetch #2: local purge completed, remote revoke pending
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [revokingPurge],
          has_personal_integrations: true,
        },
      })
      // Refetch #3: all purges and remote revokes finished with explicit succeeded status
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [],
          recent_purges: [
            {
              ...revokingPurge,
              local_purge_status: 'completed',
              remote_revoke_status: 'succeeded',
              remote_completed_at: '2026-11-27T10:00:10Z',
            },
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-all-1',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'running',
            remote_revoke_status: 'pending',
          },
        ],
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.disconnect'),
    });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.allGoogle'),
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleAllRunningLocal'),
      ),
    );
    expect(await screen.findByTestId('personal-integration-purge-p-all-1')).toBeInTheDocument();

    // Trigger next poll/refresh: local purge done, remote revoke pending
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:card.refreshLabel') }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleAllPendingRemote'),
      ),
    );

    // Trigger next poll/refresh: all background purge & revoke done -> banner flips to completed!
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:card.refreshLabel') }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleAllCompletedAndRevoked'),
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleAllPendingRemote'),
    );
  });

  it('does not claim Google authorization is revoked when tracked purge disappears or is superseded', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-google-track-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:00:02Z',
      remote_completed_at: null,
    };

    h.apiGet
      // Initial mount
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [makeConnection('google', 'calendar')],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: true,
        },
      })
      // Refetch #1: tracked purge disappears from active_purges AND is absent from recent_purges
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: false,
        },
      })
      // Refetch #2: tracked purge returns explicit `superseded` status
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [],
          active_purges: [],
          recent_purges: [
            {
              ...runningPurge,
              remote_revoke_status: 'superseded',
              remote_completed_at: '2026-11-27T10:00:08Z',
            },
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'google',
        service: 'calendar',
        purge_id: 'p-google-track-1',
        local_purge_status: 'completed',
        remote_revoke_status: 'pending',
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.disconnect') }),
    );
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.remoteRevoke'),
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleServiceUnconfirmedRemote'),
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleServiceCompletedAndRevoked'),
    );

    // Refresh -> backend reports explicit `superseded` -> must NOT claim revoked
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:card.refreshLabel') }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleServiceSuperseded'),
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleServiceCompletedAndRevoked'),
    );
  });

  it('shows read-only calendar copy and marks personal calendar unavailable when LangSmith tracing is enabled', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', {
            credentials_ready: true,
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'calendar', {
            credentials_ready: true,
            ready: false,
            langsmith_tracing_enabled: true,
          }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');

    // Card description and both calendar subtitles render via i18n keys
    expect(screen.getByText(i18n.t('settings:dalton.personalIntegrationsDesc'))).toBeInTheDocument();
    expect(googleRow).toHaveTextContent(
      i18n.t('settings:dalton.personalCalendarWrite.serviceSubtitle'),
    );
    expect(feishuRow).toHaveTextContent(
      i18n.t('settings:dalton.personalCalendarWrite.serviceSubtitle'),
    );

    // LangSmith tracing mutual exclusion badge, message, and disabled connect buttons
    expect(googleRow).toHaveTextContent(i18n.t('daltonIntegrations:status.unavailable'));
    expect(googleRow).toHaveTextContent(i18n.t('daltonIntegrations:meta.langsmithDisabled'));
    expect(googleRow.querySelector('button')).toBeDisabled();
    expect(feishuRow).toHaveTextContent(i18n.t('daltonIntegrations:status.unavailable'));
    expect(feishuRow).toHaveTextContent(i18n.t('daltonIntegrations:meta.langsmithDisabled'));
    expect(feishuRow.querySelector('button')).toBeDisabled();
  });

  it('shows remote revoke completed immediately when single Google disconnect returns succeeded', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        recent_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'google',
        service: 'calendar',
        purge_id: 'p-single-ok',
        local_purge_status: 'completed',
        remote_revoke_status: 'succeeded',
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.disconnect') }),
    );
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.remoteRevoke'),
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleServiceCompletedAndRevoked'),
      ),
    );
  });

  it('merges succeeded and not_applicable for disconnect-all Google services on shared grant', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    const pCal: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-shared-cal',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:00:02Z',
      remote_completed_at: null,
    };
    const pMail: PersonalIntegrationPurgeLedger = {
      ...pCal,
      purge_id: 'p-shared-mail',
      service: 'mail',
      remote_revoke_status: 'not_applicable',
    };

    h.apiGet
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: true,
        },
      })
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [],
          recent_purges: [
            { ...pCal, remote_revoke_status: 'succeeded', remote_completed_at: '2026-11-27T10:00:05Z' },
            pMail,
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-shared-cal',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'completed',
            remote_revoke_status: 'pending',
          },
          {
            purge_id: 'p-shared-mail',
            provider: 'google',
            service: 'mail',
            local_purge_status: 'completed',
            remote_revoke_status: 'not_applicable',
          },
        ],
      },
    });

    renderCard();

    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.disconnect'),
    });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.allGoogle'),
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.googleAllCompletedAndRevoked'),
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent(
      i18n.t('daltonIntegrations:disconnectBanner.googleAllUnconfirmed'),
    );
  });

  it('keeps connect buttons disabled during redirect and re-enables them on bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>([
      'google_calendar',
      'feishu_calendar',
      'feishu_mail',
      'google_gmail',
    ]);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar'),
          makeConnector('feishu', 'mail'),
          makeConnector('google', 'mail'),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    let resolveAuthorize!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveAuthorize = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    expect(connectButtons).toHaveLength(4);
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }

    // Clicking one connect button disables all four while request is in flight
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    // Non-persisted pageshow must not reset busy state
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }));
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Resolving with authorize_url triggers navigation and keeps buttons disabled until leaving
    act(() => {
      resolveAuthorize({
        data: {
          authorize_url: '#oauth-redirect-test',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
    });
    await waitFor(() => expect(window.location.hash).toBe('#oauth-redirect-test'));
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Restoring the page from bfcache (pageshow persisted=true) resets mutation state and refetches
    const getsBeforeRestore = h.apiGet.mock.calls.length;
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });

    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });
    await waitFor(() => expect(h.apiGet.mock.calls.length).toBeGreaterThan(getsBeforeRestore));
  });

  it('ignores stale authorize completion after bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let resolveStale!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStale = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });

    // Old in-flight authorize request finally resolves after bfcache restore:
    // must neither re-disable buttons nor trigger a stale redirect.
    await act(async () => {
      resolveStale({
        data: {
          authorize_url: '#stale-oauth-redirect',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).not.toBe('#stale-oauth-redirect');
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('ignores stale authorize error after bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let rejectStale!: (err: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectStale = reject;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });

    await act(async () => {
      rejectStale(new Error('network abort'));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByTestId('personal-integrations-banner')).not.toBeInTheDocument();
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('re-enables connect buttons after grace timeout if browser navigation does not leave the page', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: {
        authorize_url: '#cancelled-redirect',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    vi.useFakeTimers();

    await act(async () => {
      fireEvent.click(connectButtons[0]);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).toBe('#cancelled-redirect');
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Still within grace period -> stays disabled
    act(() => {
      vi.advanceTimersByTime(4_999);
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Grace period elapses with no pagehide -> buttons recover so user can retry
    act(() => {
      vi.advanceTimersByTime(1);
    });
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('keeps connect buttons disabled past grace timeout once pagehide confirms navigation started', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: {
        authorize_url: '#leaving-redirect',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    vi.useFakeTimers();

    await act(async () => {
      fireEvent.click(connectButtons[0]);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).toBe('#leaving-redirect');
    act(() => {
      window.dispatchEvent(new Event('pagehide'));
      vi.advanceTimersByTime(10_000);
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('releases redirect lock immediately in desktop shell where external OAuth opens in system browser', async () => {
    h.desktopShell = true;
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let resolveAuthorize!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveAuthorize = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      resolveAuthorize({
        data: {
          authorize_url: '#desktop-oauth-redirect',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
    });

    await waitFor(() => expect(window.location.hash).toBe('#desktop-oauth-redirect'));
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });
  });

  it('aligns action button classes and row typography with Settings page conventions', async () => {
    h.capabilities = new Set<CapabilityId>([
      'google_calendar',
      'feishu_calendar',
      'google_gmail',
    ]);
    const purge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-style-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'old-sub',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'failed_retryable',
      retry_count: 1,
      next_retry_at: null,
      last_remote_error: '503',
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:01:00Z',
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar'),
          makeConnector('google', 'mail'),
        ],
        connections: [
          makeConnection('google', 'calendar', { status: 'connected' }),
          makeConnection('google', 'mail', {
            status: 'needs_reauth',
            last_error_code: 'token_expired',
          }),
        ],
        active_purges: [purge],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const connectBtn = await screen.findByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });
    const reauthBtn = screen.getByRole('button', {
      name: i18n.t('daltonIntegrations:actions.reauthorize'),
    });
    const switchBtn = screen.getByRole('button', {
      name: i18n.t('daltonIntegrations:actions.switchAccount'),
    });
    const disconnectBtns = screen.getAllByRole('button', {
      name: i18n.t('daltonIntegrations:actions.disconnect'),
    });
    const retryRevokeBtn = screen.getByRole('button', {
      name: i18n.t('daltonIntegrations:purge.retryButton'),
    });

    for (const btn of [connectBtn, reauthBtn, switchBtn, ...disconnectBtns]) {
      expect(btn).toHaveClass('h-8', 'px-2', 'text-xs');
      expect(btn).not.toHaveClass('h-9');
      expect(btn).not.toHaveClass('text-sm');
    }

    expect(retryRevokeBtn).toHaveClass('h-8', 'gap-1', 'text-xs');
    expect(retryRevokeBtn).not.toHaveClass('h-9');
    expect(retryRevokeBtn).not.toHaveClass('text-sm');

    const googleRow = screen.getByTestId('personal-integration-row-google-calendar');
    expect(googleRow.querySelector('.settings-row-label')).toHaveTextContent(
      i18n.t('settings:dalton.personalIntegrations.services.googleCalendar'),
    );
    expect(googleRow.querySelector('.settings-row-desc')).toHaveTextContent(
      i18n.t('settings:dalton.personalCalendarWrite.serviceSubtitle'),
    );
  });

  it('renders Feishu Mail card with connect/disconnect/status parity and stays available when LangSmith tracing is active', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar', 'feishu_mail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', {
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'calendar', {
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'mail', {
            ready: true,
            credentials_ready: true,
            langsmith_tracing_enabled: false,
          }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: { authorize_url: '', provider: 'feishu', service: 'mail', intent: 'connect', expires_in: 600 },
    });

    renderCard();

    const mailRow = await screen.findByTestId('personal-integration-row-feishu-mail');
    expect(mailRow).toHaveTextContent(
      i18n.t('settings:dalton.personalIntegrations.services.feishuMail'),
    );
    expect(mailRow).toHaveTextContent(i18n.t('daltonIntegrations:services.feishuMailSubtitle'));
    expect(mailRow).toHaveTextContent(i18n.t('daltonIntegrations:status.available'));
    expect(
      screen.getByText(i18n.t('settings:dalton.personalIntegrationsDescWithFeishuMail')),
    ).toBeInTheDocument();

    const connectBtn = mailRow.querySelector('button');
    expect(connectBtn).not.toBeDisabled();
    fireEvent.click(connectBtn!);

    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/feishu/mail/authorize',
        expect.objectContaining({
          switch_account: false,
          return_to: '/settings?tab=integrations',
        }),
      ),
    );
  });

  it('supports disconnecting Feishu Mail with Scheme 2A banner and handles unexpected_write_scopes callback error', async () => {
    h.capabilities = new Set<CapabilityId>(['feishu_mail']);
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=error&provider=google&service=calendar&error_code=unexpected_write_scopes',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'mail')],
        connections: [
          makeConnection('feishu', 'mail', {
            provider_email: 'alice@everflow.cn',
            granted_scopes: [
              'offline_access',
              'mail:user_mailbox.folder:read',
              'mail:user_mailbox.message:readonly',
            ],
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'feishu',
        service: 'mail',
        purge_id: 'purge-feishu-mail-1',
        local_purge_status: 'completed',
        remote_revoke_status: 'not_applicable',
        remote_revocation_mode: 'manual_or_ttl',
        remote_access_token_max_ttl_seconds: 7200,
      },
    });

    renderCard();

    expect(await screen.findByTestId('personal-integrations-banner')).toHaveTextContent(
      i18n.t('daltonIntegrations:callback.unexpectedWriteScopes'),
    );
    const mailRow = await screen.findByTestId('personal-integration-row-feishu-mail');
    expect(mailRow).toHaveTextContent(i18n.t('daltonIntegrations:status.connected'));
    expect(mailRow).toHaveTextContent('alice@everflow.cn');

    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.disconnect') }),
    );
    const dialog = await screen.findByTestId('disconnect-integration-dialog');
    expect(dialog).toHaveTextContent(
      i18n.t('settings:dalton.personalIntegrations.disconnect.title', {
        service: i18n.t('settings:dalton.personalIntegrations.services.feishuMail'),
      }),
    );
    fireEvent.click(
      within(dialog).getByRole('button', {
        name: i18n.t('settings:dalton.personalIntegrations.disconnect.confirm'),
      }),
    );

    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/feishu/mail?mode=local_only',
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        i18n.t('daltonIntegrations:disconnectBanner.feishuCompleted'),
      ),
    );
  });

  it('shows tracker calendar write option for owner (unconnected checkbox & connected incremental grant) and hides for non-owner or without fund_automations', async () => {
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'fund_automations']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    const first = renderCard();
    const option = await screen.findByTestId('tracker-calendar-write-option');
    expect(option).toHaveTextContent(i18n.t('daltonIntegrations:trackerWrite.optionTitle'));
    expect(option.querySelector('[data-slot="checkbox"]')).toBeInTheDocument();
    const checkbox = within(option).getByRole('checkbox') as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(true);
    fireEvent.click(
      screen.getByRole('button', { name: i18n.t('daltonIntegrations:actions.connect') }),
    );

    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_tracker_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
    first.unmount();

    // Connected read-only owner sees incremental grant button
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    const second = renderCard();
    const grantBtn = await screen.findByRole('button', {
      name: i18n.t('daltonIntegrations:actions.grantTrackerWrite'),
    });
    fireEvent.click(grantBtn);
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_tracker_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
    second.unmount();

    // Owner with write scope already granted sees status badge and no extra grant button
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_tracker_write_scope: true,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    const third = renderCard();
    expect(
      await screen.findByText(i18n.t('daltonIntegrations:badges.trackerWriteGranted')),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', {
        name: i18n.t('daltonIntegrations:actions.grantTrackerWrite'),
      }),
    ).not.toBeInTheDocument();
    third.unmount();

    // Non-owner sees neither checkbox, grant button, nor write badge
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: false }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    const fourth = renderCard();
    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-write-option')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', {
        name: i18n.t('daltonIntegrations:actions.grantTrackerWrite'),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(i18n.t('daltonIntegrations:badges.trackerWriteGranted')),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-id-binding')).not.toBeInTheDocument();
    fourth.unmount();

    // The tracker settings follow the fund_automations capability only: off hides them in any profile
    vi.clearAllMocks();
    h.profile = 'core';
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    const fifth = renderCard();
    expect(
      await screen.findByText(i18n.t('settings:dalton.personalIntegrations.services.googleCalendar')),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-write-option')).not.toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-id-binding')).not.toBeInTheDocument();
    expect(
      screen.queryByText(i18n.t('daltonIntegrations:badges.trackerWriteGranted')),
    ).not.toBeInTheDocument();
    fifth.unmount();
  });

  it('allows owner to pick tracker_calendar_id from the connected calendars and trusts server has_tracker_write_scope=false even with historical write scope', async () => {
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'fund_automations']);
    const integrations = {
      connectors: [
        makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
      ],
      connections: [
        makeConnection('google', 'calendar', {
          granted_scopes: [
            'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
            'https://www.googleapis.com/auth/calendar.events',
          ],
          has_tracker_write_scope: false,
          preferences: { tracker_calendar_id: 'old-cal@group.calendar.google.com' },
        }),
      ],
      active_purges: [],
      has_personal_integrations: true,
    };
    h.apiGet.mockImplementation((url: string) =>
      Promise.resolve({
        data:
          url === '/api/v1/dalton/integrations/google/calendar/calendars'
            ? {
                calendars: [
                  { calendar_id: 'alice@gmail.com', summary: 'Alice', primary: true },
                  {
                    calendar_id: 'new-cal@group.calendar.google.com',
                    summary: 'Earnings',
                    primary: false,
                  },
                ],
              }
            : integrations,
      }),
    );
    h.apiPatch.mockResolvedValue({
      data: {
        connection: makeConnection('google', 'calendar', {
          has_tracker_write_scope: false,
          preferences: { tracker_calendar_id: 'new-cal@group.calendar.google.com' },
        }),
      },
    });

    const rendered = renderCard();
    // Server says has_tracker_write_scope=false despite historical calendar.events scope -> still shows incremental grant button
    expect(
      await screen.findByRole('button', {
        name: i18n.t('daltonIntegrations:actions.grantTrackerWrite'),
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(i18n.t('daltonIntegrations:badges.trackerWriteGranted')),
    ).not.toBeInTheDocument();

    expect(await screen.findByRole('option', { name: 'Earnings' })).toBeInTheDocument();
    const select = screen.getByTestId('tracker-calendar-id-select') as HTMLSelectElement;
    // A saved id missing from the list still shows as the current value
    expect(select.value).toBe('old-cal@group.calendar.google.com');
    expect(
      screen.getByRole('option', { name: 'old-cal@group.calendar.google.com (current)' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Alice (primary)' })).toBeInTheDocument();
    fireEvent.change(select, { target: { value: 'new-cal@group.calendar.google.com' } });
    fireEvent.click(screen.getByTestId('tracker-calendar-id-save'));

    await waitFor(() =>
      expect(h.apiPatch).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar', {
        tracker_calendar_id: 'new-cal@group.calendar.google.com',
      }),
    );
    rendered.unmount();
  });
  it('shows read-only / writable calendar status and requests write access from the grant button', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_calendar_write_scope: false,
          }),
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
              'calendar:calendar.event:create',
              'calendar:calendar.event:update',
              'calendar:calendar.event:delete',
            ],
            has_calendar_write_scope: true,
            preferences: { calendar_write_authorized: true },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');
    expect(within(googleRow).getByText('Read-only')).toBeInTheDocument();
    expect(within(feishuRow).getByText('Can edit')).toBeInTheDocument();
    expect(within(feishuRow).queryByTestId('calendar-write-grant')).not.toBeInTheDocument();

    fireEvent.click(within(googleRow).getByTestId('calendar-write-grant'));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it('shows a Feishu partial write grant as read-only and keeps the grant button', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
              'calendar:calendar.event:create',
            ],
            has_calendar_write_scope: false,
            preferences: { calendar_write_authorized: false },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'feishu',
        service: 'calendar',
        intent: 'reauth',
        expires_in: 600,
      },
    });

    renderCard();

    const feishuRow = await screen.findByTestId('personal-integration-row-feishu-calendar');
    expect(within(feishuRow).getByText('Read-only')).toBeInTheDocument();
    expect(within(feishuRow).queryByText('Can edit')).not.toBeInTheDocument();
    fireEvent.click(within(feishuRow).getByTestId('calendar-write-grant'));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/feishu/calendar/authorize', {
        switch_account: false,
        allow_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it('re-authorizing a writable calendar does not send the explicit write opt-in', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [
          makeConnection('google', 'calendar', {
            client_rotated: true,
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_calendar_write_scope: true,
            preferences: { calendar_write_authorized: true },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'reauth',
        expires_in: 600,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    fireEvent.click(
      within(googleRow).getByRole('button', {
        name: i18n.t('daltonIntegrations:actions.reauthorize'),
      }),
    );
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it.each([
    { provider: 'google' as const, cap: 'google_calendar' as const, on: true, label: 'google on' },
    { provider: 'google' as const, cap: 'google_calendar' as const, on: false, label: 'google off' },
    { provider: 'feishu' as const, cap: 'feishu_calendar' as const, on: true, label: 'feishu on' },
    { provider: 'feishu' as const, cap: 'feishu_calendar' as const, on: false, label: 'feishu off' },
  ])('calendar write subtitle and grant button follow the live capability ($label)', async ({ provider, cap, on }) => {
    h.capabilities = new Set<CapabilityId>(on ? [cap] : []);
    h.apiGet.mockResolvedValue({
      data: {
        // A cached connector flag still says the connector is enabled.
        connectors: [makeConnector(provider, 'calendar', { enabled: true })],
        connections: [
          makeConnection(provider, 'calendar', {
            granted_scopes:
              provider === 'google'
                ? [
                    'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
                    'https://www.googleapis.com/auth/calendar.events.readonly',
                  ]
                : ['offline_access', 'calendar:calendar:readonly', 'calendar:calendar.event:read'],
            has_calendar_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const row = await screen.findByTestId(`personal-integration-row-${provider}-calendar`);
    const writeDesc = 'create, edit, or delete events after you confirm';
    if (on) {
      expect(within(row).getByTestId('calendar-write-grant')).toBeInTheDocument();
      expect(within(row).getByText(new RegExp(writeDesc))).toBeInTheDocument();
      expect(document.body.textContent).toContain(writeDesc);
    } else {
      expect(within(row).queryByTestId('calendar-write-grant')).not.toBeInTheDocument();
      expect(within(row).queryByText(new RegExp(writeDesc))).not.toBeInTheDocument();
      expect(within(row).getByText('View events in private chats.')).toBeInTheDocument();
      expect(document.body.textContent).not.toContain(writeDesc);
    }
  });
  it('shows a clear non-retry banner when Feishu app write permissions are not enabled yet', async () => {
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=error&provider=feishu&service=calendar&error_code=calendar_write_app_permission_missing',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
            ],
            has_calendar_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    renderCard();

    expect(
      await screen.findByText(
        i18n.t('daltonIntegrations:personalCalendarWrite.appPermissionMissingBanner'),
      ),
    ).toBeInTheDocument();
  });

  it('renders without hardcoded Chinese in en-US and uses Team Management → Integration Credentials path in both locales', async () => {
    await i18n.changeLanguage('en-US');
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar', 'feishu_mail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { credentials_ready: false, ready: false }),
          makeConnector('feishu', 'calendar'),
          makeConnector('feishu', 'mail'),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    const view = renderCard();
    expect(
      await screen.findByText(expectedCredentialsNotReady()),
    ).toBeInTheDocument();
    expect(view.container.textContent).toContain('Team Management → Integration Credentials');
    expect(view.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    await act(async () => {
      await i18n.changeLanguage('zh-CN');
    });
    expect(
      screen.getByText(expectedCredentialsNotReady()),
    ).toBeInTheDocument();
    expect(view.container.textContent).toContain('团队管理 → 集成凭据');
    expect(view.container.textContent).not.toContain('部署设置');
    view.unmount();
  });

  it('localizes authorize error codes instead of rendering raw backend Chinese detail.message', async () => {
    await i18n.changeLanguage('en-US');
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost
      .mockRejectedValueOnce(
        new ApiError('service unavailable', 'ERR_BAD_RESPONSE', {
          status: 503,
          statusText: 'Service Unavailable',
          headers: {},
          data: {
            detail: {
              code: 'personal_integrations_not_ready',
              message:
                '管理员尚未完成该个人集成的 OAuth 凭据或加密环境配置，请先在「团队管理 → 集成凭据」配置后再连接。',
              provider: 'google',
              service: 'calendar',
              missing: ['oauth_credentials'],
            },
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('service unavailable', 'ERR_BAD_RESPONSE', {
          status: 503,
          statusText: 'Service Unavailable',
          headers: {},
          data: {
            detail: {
              code: 'personal_integrations_not_ready',
              message: '管理员尚未完成配置',
              provider: 'google',
              service: 'calendar',
              missing: ['encryption_key'],
            },
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('service unavailable', 'ERR_BAD_RESPONSE', {
          status: 503,
          statusText: 'Service Unavailable',
          headers: {},
          data: {
            detail: {
              code: 'personal_integrations_not_ready',
              reason: 'langsmith_tracing_enabled',
              message: '当前部署开启了调用追踪，个人日历不可用。',
              provider: 'google',
              service: 'calendar',
              missing: ['langsmith_tracing_disabled'],
            },
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('bad request', 'ERR_BAD_REQUEST', {
          status: 400,
          statusText: 'Bad Request',
          headers: {},
          data: {
            code: 'unknown_future_code',
            message: '服务端未翻译的中文错误',
          },
        }),
      );

    const view = renderCard();
    const connectBtn = await screen.findByRole('button', {
      name: i18n.t('daltonIntegrations:actions.connect'),
    });

    // 1. Missing oauth_credentials -> localized credentialsNotReady
    fireEvent.click(connectBtn);
    expect(
      await screen.findByText(expectedCredentialsNotReady()),
    ).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 2. Missing encryption_key -> localized envNotReady
    fireEvent.click(connectBtn);
    expect(
      await screen.findByText(i18n.t('daltonIntegrations:meta.envNotReady')),
    ).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 3. LangSmith tracing enabled -> localized langsmithDisabled
    fireEvent.click(connectBtn);
    expect(
      await screen.findByText(i18n.t('daltonIntegrations:meta.langsmithDisabled')),
    ).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);

    // 4. Unknown error code -> localized fallback, never raw Chinese payload.message
    fireEvent.click(connectBtn);
    expect(
      await screen.findByText(i18n.t('daltonIntegrations:errors.authorizeFailed')),
    ).toBeInTheDocument();
    expect(view.container.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    view.unmount();
  });

  it('maps google_account_already_connected callback error_code via shared error code table', async () => {
    await i18n.changeLanguage('zh-CN');
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    window.history.replaceState(
      null,
      '',
      '/settings/integrations?integration_status=error&provider=google&service=calendar&error_code=google_account_already_connected',
    );

    const view = renderCard();
    expect(
      await screen.findByText('该 Google 账号已绑定到其他成员。'),
    ).toBeInTheDocument();
    view.unmount();

    await i18n.changeLanguage('en-US');
    window.history.replaceState(
      null,
      '',
      '/settings/integrations?integration_status=error&provider=google&service=calendar&error_code=google_account_already_connected',
    );
    const enView = renderCard();
    expect(
      await screen.findByText('This Google account is already connected to another member.'),
    ).toBeInTheDocument();
    enView.unmount();
  });
});
