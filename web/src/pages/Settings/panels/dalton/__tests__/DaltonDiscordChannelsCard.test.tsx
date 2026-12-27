import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { useDaltonSettingsVisibility } from '@/pages/Settings/components/SettingsRail';
import {
  canShowDaltonDiscordChannelsCard,
  searchableSettings,
  SECTIONS,
  tierSatisfies,
} from '@/pages/Settings/sections';
import {
  DaltonDiscordChannelsCard,
  isValidDiscordSnowflake,
  MAX_DISCORD_CHANNEL_NAME_LENGTH,
  parseDiscordChannelInput,
} from '../DaltonDiscordChannelsCard';
import { DaltonTeamOpsPanel } from '../DaltonTeamOpsPanel';
import type {
  DaltonChannelBindingsResponse,
  DaltonChannelSettingsUpdateResponse,
  DaltonDiscordChannelEntryRequest,
  DaltonDiscordChannelVerifyResponse,
  DaltonNotifyTestResponse,
} from '@/pages/Settings/utils/daltonApi';
import { CAPABILITY_IDS, type CapabilityId } from '@/hooks/useCapabilities';
// Capabilities as an Everflow deployment reports them (every capability except the opt-in ones).
const EVERFLOW_CAPS = new Set<CapabilityId>(
  CAPABILITY_IDS.filter((id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id)),
);

const h = vi.hoisted(() => ({
  fetchBindings: vi.fn<() => Promise<DaltonChannelBindingsResponse>>(),
  verifyChannel: vi.fn<(channelId: string) => Promise<DaltonDiscordChannelVerifyResponse>>(),
  mutateDiscordChannel: vi.fn<
    (payload: DaltonDiscordChannelEntryRequest) => Promise<DaltonChannelSettingsUpdateResponse>
  >(),
  sendTest: vi.fn<(target: string) => Promise<DaltonNotifyTestResponse>>(),
  isDaltonAuth: true,
  userId: 'u-admin' as string | null,
  callerTier: 'admin' as string | null,
  callerTierPending: false,
  callerTierError: false,
  isConfirming: false,
  isPm: true,
}));

// DALTON-HOOK(standalone-core): Everflow capability fallback
// Capabilities as an Everflow deployment reports them (every capability except
// the opt-in ones): the test build is an upstream one, which turns Dalton-only
// capabilities off.
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(
    actual.CAPABILITY_IDS.filter(
      (id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id),
    ),
  );
  return {
    ...actual,
    useCapabilities: (): import('@/hooks/useCapabilities').UseCapabilitiesResult => ({
      profile: 'everflow',
      capabilities,
      hasCapability: (req) => actual.hasRequiredCapability(capabilities, req),
      capabilityState: (id) => (capabilities.has(id) ? 'on' : 'off'),
      status: 'ready',
      retry: () => {},
      brandName: 'Everflow',
      fingerprint: null,
      tickerLogosEnabled: true,
      marketEnabled: true,
      artifactCommentsEnabled: true,
      deliveryDismissSupported: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: false,
      isEverflowBuild: true,
    }),
  };
});

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({
    userId: h.userId,
    user: h.userId ? { id: h.userId } : null,
  }),
}));

vi.mock('@/pages/Settings/utils/daltonApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/Settings/utils/daltonApi')>();
  return {
    ...actual,
    fetchDaltonChannelBindings: () => h.fetchBindings(),
    verifyDaltonDiscordChannel: (channelId: string) => h.verifyChannel(channelId),
    mutateDaltonDiscordChannel: (payload: DaltonDiscordChannelEntryRequest) =>
      h.mutateDiscordChannel(payload),
    fetchDaltonFeishuGroups: async () => ({ ok: true, groups: [] }),
    fetchDaltonSystemJobs: async () => ({ ok: true, jobs: [] }),
    sendDaltonNotifyTest: (target: string) => h.sendTest(target),
  };
});

vi.mock('@/config/daltonAuth', () => ({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
}));

vi.mock('@/hooks/useTeamCredentials', () => ({
  fetchTeamCredentialsStatus: vi.fn(async () => ({
    sharing: h.isDaltonAuth ? 'team' : 'off',
    enabled: h.isDaltonAuth,
    holder_user_id: null,
    credential_user_id: 'u-1',
    is_pm: h.isPm,
    can_disconnect: h.callerTier === 'admin' || (!h.isDaltonAuth && h.isPm),
    can_invite: h.callerTier === 'admin' || h.callerTier === 'internal',
    caller_tier: h.callerTier,
    colleague_sharing_enabled: h.isDaltonAuth,
    auth_mode: h.isDaltonAuth ? 'local' : 'oss',
  })),
  useTeamCredentials: () => ({
    isShared: h.isDaltonAuth,
    canManage: h.callerTier === 'admin' || (!h.isDaltonAuth && h.isPm),
    canDisconnect: h.callerTier === 'admin' || (!h.isDaltonAuth && h.isPm),
    isPm: h.isPm,
    canInvite: h.callerTier === 'admin' || h.callerTier === 'internal',
    callerTier: h.callerTier,
    callerTierPending: h.callerTierPending,
    callerTierError: h.callerTierError,
  }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const buildSnapshot = () => {
      const isSingleUserOss = !h.isDaltonAuth && h.isPm && !h.callerTierError && !h.callerTierPending;
      const rawTier = isSingleUserOss ? 'admin' : h.callerTier;
      const ready =
        !h.callerTierPending &&
        !h.callerTierError &&
        (rawTier === 'admin' || rawTier === 'internal' || rawTier === 'external');
      const tier = ready ? rawTier : 'unknown';
      const isAdmin = ready && tier === 'admin';
      const isInternal = ready && (tier === 'admin' || tier === 'internal');
      return {
        tier,
        status: h.callerTierPending ? 'loading' : ready ? 'ready' : 'error',
        authMode: isSingleUserOss ? 'oss' : ready ? 'local' : null,
        isPlatform: false,
        isKnown: ready,
        isConfirming: h.callerTierPending || h.isConfirming,
        isMultiUserAuth: h.isDaltonAuth && ready,
        isSingleUserOss,
        isAdmin,
        isInternal,
        isExternal: ready && tier === 'external',
        canActAsOwner: isInternal,
        canPublishPublic: isAdmin,
        canInvite: !isSingleUserOss && isInternal,
        isTeamCredentialsShared: h.isDaltonAuth,
        canManageCredentials: isAdmin,
        isPm: h.isPm,
        colleagueSharingEnabled: false,
      };
    };
    const snapshot = buildSnapshot();
    return {
      ...snapshot,
      getLatestIdentity: () => buildSnapshot(),
      isConfirmingNow: () => buildSnapshot().isConfirming,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params && Object.keys(params).length > 0 ? `${key}:${JSON.stringify(params)}` : key,
  }),
}));

vi.mock('../DaltonWeixinBotCard', () => ({
  DaltonWeixinBotCard: () => <div data-testid="mock-weixin-bot-card" />,
}));

vi.mock('../DaltonFeishuGroupsCard', () => ({
  DaltonFeishuGroupsCard: () => <div data-testid="mock-feishu-groups-card" />,
}));

vi.mock('../DaltonSystemJobsCard', () => ({
  DaltonSystemJobsCard: () => <div data-testid="mock-system-jobs-card" />,
}));

vi.mock('../DaltonFeedbackCard', () => ({
  DaltonFeedbackCard: () => <div data-testid="mock-feedback-card" />,
}));

vi.mock('../DaltonNotifyTargetsCard', () => ({
  DaltonNotifyTargetsCard: () => <div data-testid="mock-notify-targets-card" />,
}));

function makeBindings(
  overrides: Partial<DaltonChannelBindingsResponse> = {},
): DaltonChannelBindingsResponse {
  return {
    user_id: 'u-admin',
    user_tier: 'admin',
    home_workspace_id: 'ws-home',
    bindings: {
      feishu: {
        linked: true,
        platform: 'feishu',
        platform_user_id: 'ou_1',
        platform_username: 'Ada',
        updated_at: null,
      },
      discord: {
        linked: true,
        platform: 'discord',
        platform_user_id: '111222333444555666',
        platform_username: 'ada#0001',
        updated_at: null,
      },
      weixin: {
        linked: false,
        platform: 'weixin',
        platform_user_id: null,
        platform_username: null,
        updated_at: null,
      },
    },
    identities: {},
    settings: {
      version: 'v3',
      apps: {
        feishu: {
          preferred: 'feishu:@me',
          chats: { 'feishu:oc_keep': { workspace_id: 'ws-1', name: 'Feishu Keep' } },
          automation_output: {},
          agent_messages: { enabled: true, allowed: ['feishu:@me'] },
        },
        discord: {
          preferred: 'discord:@me',
          chats: {
            'discord:100000000000000004': {
              workspace_id: 'ws-semi',
              name: 'Semi Desk',
            },
          },
          automation_output: { 'ws-semi': 'discord:100000000000000004' },
          agent_messages: { enabled: true, allowed: ['discord:@me'] },
        },
      },
    },
    chat_bindings: [
      {
        platform: 'discord',
        chat_address: 'discord:100000000000000004',
        chat_name: 'Semi Desk',
        workspace_id: 'ws-semi',
        bound_by_user_id: 'u-admin',
        last_used_at: 1763500000,
      },
    ],
    weixin_bot: null,
    ...overrides,
  };
}

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonDiscordChannelsCard />
    </QueryClientProvider>,
  );
}

describe('parseDiscordChannelInput & isValidDiscordSnowflake', () => {
  it('enforces 17-20 digit snowflakes < 2^64, accepts channel/message URLs, and rejects DM links', () => {
    expect(isValidDiscordSnowflake('100000000000000003')).toBe(true);
    expect(isValidDiscordSnowflake('18446744073709551615')).toBe(true);
    expect(isValidDiscordSnowflake('18446744073709551616')).toBe(false);
    expect(isValidDiscordSnowflake('9'.repeat(32))).toBe(false);
    expect(isValidDiscordSnowflake('1234567890123456')).toBe(false);

    expect(parseDiscordChannelInput('100000000000000003')).toEqual({
      channelId: '100000000000000003',
    });
    expect(
      parseDiscordChannelInput(
        'https://discord.com/channels/700000001000000001/100000000000000003',
      ),
    ).toEqual({ channelId: '100000000000000003' });
    expect(
      parseDiscordChannelInput(
        'https://discord.com/channels/700000001000000001/100000000000000003/',
      ),
    ).toEqual({ channelId: '100000000000000003' });
    expect(
      parseDiscordChannelInput(
        'https://discord.com/channels/700000001000000001/100000000000000003/300000000000000099',
      ),
    ).toEqual({ channelId: '100000000000000003' });
    expect(
      parseDiscordChannelInput('https://discord.com/channels/@me/100000000000000003'),
    ).toEqual({ channelId: null, reason: 'dm_link' });
    expect(
      parseDiscordChannelInput('https://discord.com/channels/@me/100000000000000003/999999'),
    ).toEqual({ channelId: null, reason: 'dm_link' });
    expect(parseDiscordChannelInput('9'.repeat(32))).toEqual({
      channelId: null,
      reason: 'invalid',
    });
    expect(parseDiscordChannelInput('not-a-channel')).toEqual({
      channelId: null,
      reason: 'invalid',
    });
    expect(parseDiscordChannelInput('https://example.com/channels/1/2')).toEqual({
      channelId: null,
      reason: 'invalid',
    });
  });
});

describe('DaltonDiscordChannelsCard', () => {
  beforeEach(() => {
    h.fetchBindings.mockReset();
    h.verifyChannel.mockReset();
    h.mutateDiscordChannel.mockReset();
    h.isDaltonAuth = true;
    h.userId = 'u-admin';
    h.callerTier = 'admin';
    h.callerTierPending = false;
    h.callerTierError = false;
    h.isConfirming = false;
    h.isPm = true;
  });

  it('renders registered Discord channels with name, ID, test, rename, and remove controls (no last-used metadata)', async () => {
    h.fetchBindings.mockResolvedValueOnce(makeBindings());

    renderCard();

    expect(await screen.findByText('Semi Desk')).toBeInTheDocument();
    const row = screen.getByTestId('dalton-discord-channel-row-100000000000000004');
    expect(row).toHaveTextContent('100000000000000004');
    expect(row).not.toHaveTextContent('lastUsedLabel');
    expect(row).not.toHaveTextContent('neverUsed');
    expect(
      screen.getByTestId('dalton-discord-channel-remove-100000000000000004'),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId('dalton-discord-channel-test-100000000000000004'),
    ).toBeInTheDocument();
  });

  it('renders empty state when no Discord channels are registered', async () => {
    h.fetchBindings.mockResolvedValueOnce(
      makeBindings({ settings: { version: 'v1', apps: {} }, chat_bindings: [] }),
    );

    renderCard();

    expect(await screen.findByText('dalton:discordChannels.empty')).toBeInTheDocument();
  });

  it('hides legacy guild/channel keys from registered list, shows legacy count note, and deduplicates by channel ID', async () => {
    h.fetchBindings.mockResolvedValue(
      makeBindings({
        settings: {
          version: 'v3',
          apps: {
            discord: {
              preferred: 'discord:@me',
              chats: {
                'discord:700000001000000001/100000000000000003': {
                  workspace_id: 'ws-semi',
                  name: 'Gateway Thread Format',
                },
                'discord:100000000000000004': {
                  workspace_id: null,
                  name: 'Semi Desk',
                },
              },
              automation_output: {},
              agent_messages: { enabled: true, allowed: ['discord:@me'] },
            },
          },
        },
      }),
    );
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'research-reports',
      detail: null,
    });
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v4',
      settings: {},
      changes: ['Updated discord channel settings'],
    });

    renderCard();

    expect(await screen.findByText('Semi Desk')).toBeInTheDocument();
    expect(screen.queryByText('Gateway Thread Format')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-discord-channels-legacy-note')).toHaveTextContent(
      'dalton:discordChannels.legacyBindingsNote:{"count":1}',
    );

    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000004' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      'dalton:discordChannels.alreadyAdded',
    );
    expect(h.verifyChannel).not.toHaveBeenCalled();

    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    await waitFor(() => {
      expect(h.verifyChannel).toHaveBeenCalledWith('100000000000000003');
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'add',
        channel_id: '100000000000000003',
        version: 'v3',
        name: 'research-reports',
      });
    });
  });

  it('extracts channel ID from Discord link, verifies with backend, and submits single-entry add', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'research-reports',
      detail: null,
    });
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v4',
      settings: {},
      changes: ['Updated discord channel settings'],
    });

    renderCard();

    const idInput = await screen.findByTestId('dalton-discord-channel-id-input');
    const nameInput = screen.getByTestId('dalton-discord-channel-name-input');
    const addBtn = screen.getByTestId('dalton-discord-channel-add-btn');

    fireEvent.change(idInput, {
      target: { value: 'https://discord.com/channels/700000001000000001/100000000000000003' },
    });
    fireEvent.change(nameInput, { target: { value: 'Daily Reports' } });
    fireEvent.click(addBtn);

    await waitFor(() => {
      expect(h.verifyChannel).toHaveBeenCalledWith('100000000000000003');
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'add',
        channel_id: '100000000000000003',
        version: 'v3',
        name: 'Daily Reports',
      });
    });
  });

  it('rejects @me DM links, out-of-range IDs, and >255-char names on add and rename', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());

    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: 'https://discord.com/channels/@me/100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      'dalton:discordChannels.dmLinkNotAllowed',
    );

    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '9'.repeat(32) },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      'dalton:discordChannels.invalidChannelId',
    );

    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.change(screen.getByTestId('dalton-discord-channel-name-input'), {
      target: { value: 'x'.repeat(MAX_DISCORD_CHANNEL_NAME_LENGTH + 1) },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      `dalton:discordChannels.nameTooLong:{"max":${MAX_DISCORD_CHANNEL_NAME_LENGTH}}`,
    );

    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-100000000000000004'));
    fireEvent.change(
      screen.getByTestId('dalton-discord-channel-rename-input-100000000000000004'),
      { target: { value: 'y'.repeat(MAX_DISCORD_CHANNEL_NAME_LENGTH + 1) } },
    );
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-save-100000000000000004'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      `dalton:discordChannels.nameTooLong:{"max":${MAX_DISCORD_CHANNEL_NAME_LENGTH}}`,
    );

    expect(h.verifyChannel).not.toHaveBeenCalled();
    expect(h.mutateDiscordChannel).not.toHaveBeenCalled();
  });

  it('counts Unicode code points for emoji names (accepts 128 and 255 emojis, rejects 256)', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.verifyChannel.mockResolvedValue({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'reports',
      detail: null,
    });
    h.mutateDiscordChannel.mockResolvedValue({
      version: 'v4',
      settings: {},
      changes: ['Updated discord channel settings'],
    });

    const emoji128 = '📊'.repeat(128); // UTF-16 length = 256, code points = 128
    const emoji255 = '📊'.repeat(255); // UTF-16 length = 510, code points = 255
    const emoji256 = '📊'.repeat(256); // UTF-16 length = 512, code points = 256

    renderCard();

    // 1. Add with 128 emojis (UTF-16 .length === 256) succeeds
    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.change(screen.getByTestId('dalton-discord-channel-name-input'), {
      target: { value: emoji128 },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    await waitFor(() => {
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'add',
        channel_id: '100000000000000003',
        version: 'v3',
        name: emoji128,
      });
    });

    // 2. Rename to 255 emojis succeeds
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-100000000000000004'));
    fireEvent.change(
      screen.getByTestId('dalton-discord-channel-rename-input-100000000000000004'),
      { target: { value: emoji255 } },
    );
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-save-100000000000000004'));

    await waitFor(() => {
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'rename',
        channel_id: '100000000000000004',
        version: 'v3',
        name: emoji255,
      });
    });

    // 3. Add with 256 emojis is rejected client-side
    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '300000000000000056' },
    });
    fireEvent.change(screen.getByTestId('dalton-discord-channel-name-input'), {
      target: { value: emoji256 },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      `dalton:discordChannels.nameTooLong:{"max":${MAX_DISCORD_CHANNEL_NAME_LENGTH}}`,
    );

    // 4. Rename to 256 emojis is rejected client-side
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-100000000000000004'));
    fireEvent.change(
      screen.getByTestId('dalton-discord-channel-rename-input-100000000000000004'),
      { target: { value: emoji256 } },
    );
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-save-100000000000000004'));
    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      `dalton:discordChannels.nameTooLong:{"max":${MAX_DISCORD_CHANNEL_NAME_LENGTH}}`,
    );
    expect(h.mutateDiscordChannel).toHaveBeenCalledTimes(2);
  });

  it('shows missing-binding badge when chat_bindings lacks a user chat and preserves custom name when re-adding with blank name input', async () => {
    h.fetchBindings.mockResolvedValue(
      makeBindings({
        chat_bindings: [],
      }),
    );
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000004',
      channel_name: 'discord-server-default-name',
      detail: null,
    });
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v4',
      settings: {},
      changes: ['Restored discord shared binding'],
    });

    renderCard();

    const row = await screen.findByTestId('dalton-discord-channel-row-100000000000000004');
    expect(row).toHaveTextContent('dalton:discordChannels.missingBindingBadge');
    expect(row).not.toHaveTextContent('dalton:discordChannels.registeredBadge');

    fireEvent.change(screen.getByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000004' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    await waitFor(() => {
      expect(h.verifyChannel).toHaveBeenCalledWith('100000000000000004');
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'add',
        channel_id: '100000000000000004',
        version: 'v3',
      });
    });
  });

  it('surfaces backend message and problems when mutation fails with 400', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'reports',
      detail: null,
    });
    h.mutateDiscordChannel.mockRejectedValueOnce(
      new ApiError('Request failed with status code 400', 'ERR_BAD_REQUEST', {
        status: 400,
        statusText: 'Bad Request',
        headers: {},
        data: {
          code: 'invalid',
          message: 'Settings validation failed',
          problems: [
            {
              field: 'discord.chats["discord:100000000000000003"]',
              message: 'already registered',
            },
          ],
        },
      }),
    );

    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    const errBox = await screen.findByTestId('dalton-discord-channels-error');
    expect(errBox).toHaveTextContent('Settings validation failed');
    expect(errBox).toHaveTextContent(
      'discord.chats["discord:100000000000000003"]: already registered',
    );
    expect(errBox).not.toHaveTextContent('Request failed with status code 400');
  });

  it('allows adding when backend returns no_token and shows online-verify warning', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: false,
      reason: 'no_token',
      channel_id: '100000000000000003',
      channel_name: null,
      detail: null,
    });
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v4',
      settings: {},
      changes: [],
    });

    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    expect(
      await screen.findByTestId('dalton-discord-channels-no-token-notice'),
    ).toHaveTextContent('dalton:discordChannels.noTokenNotice');
    expect(h.mutateDiscordChannel).toHaveBeenCalledTimes(1);
  });

  it('shows verification error and skips mutation when channel fails backend check', async () => {
    h.fetchBindings.mockResolvedValueOnce(makeBindings());
    h.verifyChannel.mockResolvedValueOnce({
      ok: false,
      verified: false,
      reason: 'verification_failed',
      channel_id: '100000000000000003',
      channel_name: null,
      detail: 'Discord channel target must be a guild text channel.',
    });

    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    expect(await screen.findByTestId('dalton-discord-channels-error')).toHaveTextContent(
      'Discord channel target must be a guild text channel.',
    );
    expect(h.mutateDiscordChannel).not.toHaveBeenCalled();
  });

  it('shows refresh-and-retry notice on 409 version_conflict without auto-overwriting', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.verifyChannel.mockResolvedValueOnce({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'reports',
      detail: null,
    });
    h.mutateDiscordChannel.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: {
          code: 'version_conflict',
          message: 'Channel settings version conflict',
        },
      }),
    );

    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));

    expect(
      await screen.findByTestId('dalton-discord-channels-version-conflict'),
    ).toHaveTextContent('dalton:discordChannels.versionConflict');
    expect(h.mutateDiscordChannel).toHaveBeenCalledTimes(1);
  });

  it('supports renaming a channel', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v4',
      settings: {},
      changes: [],
    });

    renderCard();

    fireEvent.click(await screen.findByTestId('dalton-discord-channel-rename-100000000000000004'));
    const renameInput = screen.getByTestId('dalton-discord-channel-rename-input-100000000000000004');
    fireEvent.change(renameInput, { target: { value: 'Semi Research' } });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-save-100000000000000004'));

    await waitFor(() => {
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'rename',
        channel_id: '100000000000000004',
        version: 'v3',
        name: 'Semi Research',
      });
    });
  });

  it('shows card and search entry only for verified admin in both Dalton auth and OSS local mode', async () => {
    // 1. Search visibility predicate (sections.ts)
    expect(
      searchableSettings(false, { capabilities: EVERFLOW_CAPS, callerTier: 'admin', discordChannelsAdmin: true }).map(
        (e) => e.anchor,
      ),
    ).toContain('dalton-discord-channels');
    expect(
      searchableSettings(false, { capabilities: EVERFLOW_CAPS, callerTier: 'admin', discordChannelsAdmin: false }).map(
        (e) => e.anchor,
      ),
    ).not.toContain('dalton-discord-channels');
    expect(
      canShowDaltonDiscordChannelsCard({ callerTier: 'internal', discordChannelsAdmin: false }),
    ).toBe(false);
    expect(
      canShowDaltonDiscordChannelsCard({ callerTier: 'external' }),
    ).toBe(false);

    // 2. Dalton auth mode: admin shows, internal/external hide
    h.fetchBindings.mockResolvedValue(makeBindings({ user_tier: 'admin' }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });

    h.isDaltonAuth = true;
    h.callerTier = 'external';
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <DaltonTeamOpsPanel />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId('dalton-discord-channels-card')).not.toBeInTheDocument();

    h.callerTier = 'internal';
    rerender(
      <QueryClientProvider client={client}>
        <DaltonTeamOpsPanel />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId('dalton-discord-channels-card')).not.toBeInTheDocument();

    h.callerTier = 'admin';
    rerender(
      <QueryClientProvider client={client}>
        <DaltonTeamOpsPanel />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId('dalton-discord-channels-card')).toBeInTheDocument();

    // 3. Single-user OSS mode (isDaltonAuth=false, isPm=true): useCallerIdentity grants single-user admin
    const ossClientAdmin = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    h.isDaltonAuth = false;
    h.callerTier = null;
    h.isPm = true;
    h.fetchBindings.mockResolvedValue(makeBindings({ user_tier: 'admin' }));
    render(
      <QueryClientProvider client={ossClientAdmin}>
        <DaltonTeamOpsPanel />
      </QueryClientProvider>,
    );
    await waitFor(() => {
      expect(screen.getAllByTestId('dalton-discord-channels-card')).toHaveLength(2);
    });
  });

  it('fails closed without falling back to /channels/bindings user_tier when identity fails or is non-admin', async () => {
    const createClient = () =>
      new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });

    // 1. /credentials/status failed (callerTierError=true, callerTier=null), even if /channels/bindings returns admin -> fail closed
    h.isDaltonAuth = true;
    h.userId = 'u-admin';
    h.callerTier = null;
    h.callerTierError = true;
    h.callerTierPending = false;
    h.fetchBindings.mockClear();
    h.fetchBindings.mockResolvedValue(makeBindings({ user_tier: 'admin' }));

    const failClosedClient = createClient();
    const { result: errHook } = renderHook(() => useDaltonSettingsVisibility(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={failClosedClient}>{children}</QueryClientProvider>
      ),
    });

    expect(errHook.current.callerTier).toBeNull();
    expect(errHook.current.discordChannelsAdmin).toBe(false);
    expect(tierSatisfies(errHook.current.callerTier, SECTIONS.teamChannels.minTier)).toBe(false);
    expect(searchableSettings(false, errHook.current).map((e) => e.anchor)).not.toContain(
      'dalton-discord-channels',
    );
    expect(h.fetchBindings).not.toHaveBeenCalled();

    const { container: errContainer } = render(
      <QueryClientProvider client={failClosedClient}>
        <DaltonTeamOpsPanel />
      </QueryClientProvider>,
    );
    expect(errContainer.querySelector('[data-testid="dalton-discord-channels-card"]')).toBeNull();

    // 2. Identity says internal even if /channels/bindings returns admin -> stays internal, never escalates
    h.callerTier = 'internal';
    h.callerTierError = false;
    h.fetchBindings.mockResolvedValue(makeBindings({ user_tier: 'admin' }));
    const internalClient = createClient();
    const { result: internalHook } = renderHook(() => useDaltonSettingsVisibility(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={internalClient}>{children}</QueryClientProvider>
      ),
    });

    expect(internalHook.current.callerTier).toBe('internal');
    expect(internalHook.current.discordChannelsAdmin).toBe(false);
  });

  it('disables add/rename controls during isConfirming and blocks mutations when getLatestIdentity() downgrades before save', async () => {
    h.isConfirming = true;
    h.fetchBindings.mockResolvedValue(makeBindings());

    const { unmount } = renderCard();
    expect(await screen.findByTestId('dalton-discord-channel-id-input')).toBeDisabled();
    expect(screen.getByTestId('dalton-discord-channel-add-btn')).toBeDisabled();
    expect(screen.getByTestId('dalton-discord-channel-rename-100000000000000004')).toBeDisabled();
    unmount();

    // If identity downgrades while verify is in flight, runChannelMutation blocks the mutation synchronously.
    h.isConfirming = false;
    let resolveVerify!: (res: DaltonDiscordChannelVerifyResponse) => void;
    h.verifyChannel.mockImplementationOnce(
      () =>
        new Promise<DaltonDiscordChannelVerifyResponse>((resolve) => {
          resolveVerify = resolve;
        }),
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const view = render(
      <QueryClientProvider client={client}>
        <DaltonDiscordChannelsCard />
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByTestId('dalton-discord-channel-id-input'), {
      target: { value: '100000000000000003' },
    });
    fireEvent.click(screen.getByTestId('dalton-discord-channel-add-btn'));
    await waitFor(() => expect(h.verifyChannel).toHaveBeenCalledTimes(1));

    // Identity starts confirming / downgrades before verify resolves.
    h.isConfirming = true;
    resolveVerify({
      ok: true,
      verified: true,
      reason: null,
      channel_id: '100000000000000003',
      channel_name: 'research-reports',
      detail: null,
    });

    await waitFor(() =>
      expect(screen.getByTestId('dalton-discord-channel-add-btn')).toHaveTextContent(
        'dalton:discordChannels.addButton',
      ),
    );
    expect(screen.getByTestId('dalton-discord-channel-add-btn')).toBeDisabled();
    expect(h.mutateDiscordChannel).not.toHaveBeenCalled();

    // Stale rename save click after identity downgrades is also blocked synchronously.
    h.isConfirming = false;
    view.rerender(
      <QueryClientProvider client={client}>
        <DaltonDiscordChannelsCard />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-100000000000000004'));
    fireEvent.change(
      screen.getByTestId('dalton-discord-channel-rename-input-100000000000000004'),
      { target: { value: 'New Name' } },
    );
    h.callerTier = 'internal';
    fireEvent.click(screen.getByTestId('dalton-discord-channel-rename-save-100000000000000004'));
    expect(h.mutateDiscordChannel).not.toHaveBeenCalled();
  });

  it('sends a test notification to a registered Discord channel', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.sendTest.mockReset().mockResolvedValueOnce({
      ok: true,
      detail: null,
      error_code: null,
    });

    renderCard();
    const testBtn = await screen.findByTestId('dalton-discord-channel-test-100000000000000004');
    fireEvent.click(testBtn);

    await waitFor(() =>
      expect(h.sendTest).toHaveBeenCalledWith('discord:channel:100000000000000004'),
    );
    expect(
      await screen.findByTestId('dalton-discord-channel-test-ok-100000000000000004'),
    ).toBeInTheDocument();
  });

  it('maps Discord test notification failures by error code and HTTP status without rendering raw backend detail', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());
    h.sendTest
      .mockReset()
      .mockRejectedValueOnce(
        new ApiError('Not Found', 'ERR_BAD_REQUEST', {
          status: 404,
          statusText: 'Not Found',
          headers: {},
          data: {
            detail: {
              code: 'discord_channel_not_registered',
              message: '后端中文未登记原文',
            },
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('Forbidden', 'ERR_BAD_REQUEST', {
          status: 403,
          statusText: 'Forbidden',
          headers: {},
          data: {
            detail: {
              code: 'discord_channel_forbidden',
              message: '后端中文权限原文',
            },
          },
        }),
      )
      .mockResolvedValueOnce({
        ok: false,
        detail: '后端中文推送关闭原文',
        error_code: 'capability_disabled',
      })
      .mockResolvedValueOnce({
        ok: false,
        detail: '后端中文网关不可用原文',
        error_code: 'unavailable',
      })
      .mockResolvedValueOnce({
        ok: false,
        detail: '后端中文总开关关闭原文',
        error_code: 'toggle_off',
      });

    renderCard();
    const testBtn = await screen.findByTestId('dalton-discord-channel-test-100000000000000004');

    // 404 / discord_channel_not_registered
    fireEvent.click(testBtn);
    const err404 = await screen.findByTestId(
      'dalton-discord-channel-test-err-100000000000000004',
    );
    expect(err404).toHaveTextContent('settings:dalton.discordChannelsTestNotRegistered');
    expect(err404).not.toHaveTextContent('后端中文未登记原文');

    // 403 / discord_channel_forbidden
    fireEvent.click(testBtn);
    await waitFor(() =>
      expect(
        screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
      ).toHaveTextContent('settings:dalton.discordChannelsTestForbidden'),
    );
    expect(
      screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
    ).not.toHaveTextContent('后端中文权限原文');

    // 200 ok=false with error_code=capability_disabled
    fireEvent.click(testBtn);
    await waitFor(() =>
      expect(
        screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
      ).toHaveTextContent('settings:dalton.discordChannelsTestPushDisabled'),
    );
    expect(
      screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
    ).not.toHaveTextContent('后端中文推送关闭原文');

    // 200 ok=false with error_code=unavailable
    fireEvent.click(testBtn);
    await waitFor(() =>
      expect(
        screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
      ).toHaveTextContent('settings:dalton.discordChannelsTestServiceUnavailable'),
    );
    expect(
      screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
    ).not.toHaveTextContent('后端中文网关不可用原文');

    // 200 ok=false with error_code=toggle_off
    fireEvent.click(testBtn);
    await waitFor(() =>
      expect(
        screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
      ).toHaveTextContent('settings:dalton.discordChannelsTestPushDisabled'),
    );
    expect(
      screen.getByTestId('dalton-discord-channel-test-err-100000000000000004'),
    ).not.toHaveTextContent('后端中文总开关关闭原文');
  });

  it('merges shared chat_bindings with personal chats, prefers bindingName, preserves missingBindingBadge, and removes with confirmation', async () => {
    const sharedOnlyId = '400000000000000001';
    const residualPersonalId = '400000000000000002';
    const bothId = '400000000000000003';

    h.fetchBindings.mockResolvedValue({
      ...makeBindings(),
      bindings: {
        feishu: { platform: 'feishu', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
        discord: { platform: 'discord', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
        weixin: { platform: 'weixin', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
      },
      settings: {
        version: 'v1',
        apps: {
          discord: {
            chats: {
              [`discord:${residualPersonalId}`]: { workspace_id: null, name: 'Residual Only' },
              [`discord:${bothId}`]: { workspace_id: null, name: 'Stale Local Name' },
            },
          },
        },
      },
      chat_bindings: [
        {
          platform: 'discord',
          chat_address: `discord:${sharedOnlyId}`,
          chat_name: 'Admin A Shared Desk',
          workspace_id: null,
          bound_by_user_id: 'u-admin-a',
          last_used_at: null,
        },
        {
          platform: 'discord',
          chat_address: `discord:${bothId}`,
          chat_name: 'Authoritative Shared Name',
          workspace_id: null,
          bound_by_user_id: 'u-admin-a',
          last_used_at: null,
        },
      ],
    });
    h.mutateDiscordChannel.mockResolvedValueOnce({
      version: 'v1',
      settings: {},
      changes: [`discord.chats.discord:${sharedOnlyId}`],
    });

    renderCard();

    // Shared-only channel is visible to Admin B with registeredBadge & enabled test button
    const sharedRow = await screen.findByTestId(`dalton-discord-channel-row-${sharedOnlyId}`);
    expect(sharedRow).toHaveTextContent('Admin A Shared Desk');
    expect(screen.getByTestId(`dalton-discord-channel-test-${sharedOnlyId}`)).not.toBeDisabled();

    // Authoritative shared bindingName takes precedence over stale personal cfgName
    const bothRow = screen.getByTestId(`dalton-discord-channel-row-${bothId}`);
    expect(bothRow).toHaveTextContent('Authoritative Shared Name');
    expect(bothRow).not.toHaveTextContent('Stale Local Name');

    // Residual personal-only channel preserves missingBindingBadge & disabled test button
    const residualRow = screen.getByTestId(`dalton-discord-channel-row-${residualPersonalId}`);
    expect(residualRow).toHaveTextContent('dalton:discordChannels.missingBindingBadge');
    expect(screen.getByTestId(`dalton-discord-channel-test-${residualPersonalId}`)).toBeDisabled();

    // Click Remove -> confirm dialog -> calls action='remove' with version='v1'
    fireEvent.click(screen.getByTestId(`dalton-discord-channel-remove-${sharedOnlyId}`));
    expect(h.mutateDiscordChannel).not.toHaveBeenCalled();

    const confirmBtn = await screen.findByRole('button', {
      name: 'settings:dalton.discordChannelsRemoveButton',
    });
    fireEvent.click(confirmBtn);

    await waitFor(() =>
      expect(h.mutateDiscordChannel).toHaveBeenCalledWith({
        action: 'remove',
        channel_id: sharedOnlyId,
        version: 'v1',
      }),
    );
    expect(
      await screen.findByTestId('dalton-discord-channels-remove-success'),
    ).toBeInTheDocument();
  });

  it('renders inline 409 channel_in_use references (including ops_notify_unverified), channel_concurrent_update, and 404 not_found notices', async () => {
    const channelId = '400000000000000099';
    h.fetchBindings.mockResolvedValue({
      ...makeBindings(),
      bindings: {
        feishu: { platform: 'feishu', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
        discord: { platform: 'discord', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
        weixin: { platform: 'weixin', linked: false, platform_user_id: null, platform_username: null, updated_at: null },
      },
      settings: { version: 'v4', apps: {} },
      chat_bindings: [
        {
          platform: 'discord',
          chat_address: `discord:${channelId}`,
          chat_name: 'Desk Alerts',
          workspace_id: null,
          bound_by_user_id: 'u-admin',
          last_used_at: null,
        },
      ],
    });

    h.mutateDiscordChannel
      .mockRejectedValueOnce(
        new ApiError('Conflict', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: {
            code: 'channel_in_use',
            message: '运维通知目标未能核对',
            references: [
              { kind: 'company_automation', name: 'Sector Brief', automation_id: 'a-1' },
              { kind: 'personal_automation', name: 'My Digest', owner: 'Alice', automation_id: 'a-2' },
              { kind: 'data_task', name: 'Daily Macro', job_key: 'macro' },
              { kind: 'personal_notify_route', owner: 'Alice', route: 'earnings' },
              { kind: 'personal_preferred', owner: 'Alice' },
              { kind: 'workspace_output', owner: 'Alice', workspace: 'Semi WS' },
              { kind: 'agent_messages_allowed', owner: 'Alice' },
              { kind: 'ops_notify_target' },
              { kind: 'ops_notify_unverified' },
            ],
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('Conflict', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: {
            code: 'channel_concurrent_update',
            message: '频道刚被更新，请重试。',
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('Not Found', 'ERR_BAD_REQUEST', {
          status: 404,
          statusText: 'Not Found',
          headers: {},
          data: {
            code: 'not_found',
            message: 'Discord channel is not registered.',
          },
        }),
      );

    renderCard();

    // 1. 409 channel_in_use renders inline notice with all 9 reference kinds
    fireEvent.click(await screen.findByTestId(`dalton-discord-channel-remove-${channelId}`));
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.discordChannelsRemoveButton' }),
    );
    const inUseNotice = await screen.findByTestId(`dalton-discord-channel-in-use-${channelId}`);
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsInUseIntro');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefCompanyAutomation');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefPersonalAutomation');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefDataTask');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefPersonalNotifyRoute');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefPersonalPreferred');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefWorkspaceOutput');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefAgentMessagesAllowed');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefOpsNotifyTarget');
    expect(inUseNotice).toHaveTextContent('settings:dalton.discordChannelsRefOpsNotifyUnverified');

    // 2. 409 channel_concurrent_update renders retry notice and clears stale inline notice
    fireEvent.click(screen.getByTestId(`dalton-discord-channel-remove-${channelId}`));
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.discordChannelsRemoveButton' }),
    );
    const concNotice = await screen.findByTestId('dalton-discord-channels-concurrent-update');
    expect(concNotice).toHaveTextContent('settings:dalton.discordChannelsConcurrentUpdate');
    expect(
      screen.queryByTestId(`dalton-discord-channel-in-use-${channelId}`),
    ).not.toBeInTheDocument();

    // 3. 404 not_found renders already-removed notice
    fireEvent.click(screen.getByTestId(`dalton-discord-channel-remove-${channelId}`));
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.discordChannelsRemoveButton' }),
    );
    const notFoundNotice = await screen.findByTestId('dalton-discord-channels-not-found');
    expect(notFoundNotice).toHaveTextContent('settings:dalton.discordChannelsNotFound');
  });

  it('ships all 19 Step 2 Discord channel removal locale keys in both zh-CN and en-US', async () => {
    const [zhMod, enMod] = await Promise.all([
      import('@/locales/settings/zh-CN.json'),
      import('@/locales/settings/en-US.json'),
    ]);
    const zhDalton = zhMod.default.dalton as Record<string, unknown>;
    const enDalton = enMod.default.dalton as Record<string, unknown>;
    const requiredKeys = [
      'discordChannelsRemoveButton',
      'discordChannelsRemoving',
      'discordChannelsRemoveAria',
      'discordChannelsRemoveTitle',
      'discordChannelsRemoveConfirm',
      'discordChannelsRemoveSuccess',
      'discordChannelsRemoveLoginRequired',
      'discordChannelsNotFound',
      'discordChannelsConcurrentUpdate',
      'discordChannelsInUseIntro',
      'discordChannelsRefCompanyAutomation',
      'discordChannelsRefPersonalAutomation',
      'discordChannelsRefDataTask',
      'discordChannelsRefPersonalNotifyRoute',
      'discordChannelsRefPersonalPreferred',
      'discordChannelsRefWorkspaceOutput',
      'discordChannelsRefAgentMessagesAllowed',
      'discordChannelsRefOpsNotifyTarget',
      'discordChannelsRefOpsNotifyUnverified',
    ];
    for (const key of requiredKeys) {
      expect(typeof zhDalton[key]).toBe('string');
      expect((zhDalton[key] as string).trim().length).toBeGreaterThan(0);
      expect(typeof enDalton[key]).toBe('string');
      expect((enDalton[key] as string).trim().length).toBeGreaterThan(0);
      expect(enDalton[key] as string).not.toMatch(/[\u4e00-\u9fff]/);
    }
  });

  it('hides remove button and shows login notice in single-user oss mode while keeping remove for logged-in admin', async () => {
    h.fetchBindings.mockResolvedValue(makeBindings());

    // 1. Single-user oss mode: no remove button, login-required notice shown
    h.isDaltonAuth = false;
    h.isPm = true;
    const { unmount } = renderCard();

    expect(
      await screen.findByTestId('dalton-discord-channel-row-100000000000000004'),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId('dalton-discord-channel-remove-100000000000000004'),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId('dalton-discord-channels-remove-login-required'),
    ).toHaveTextContent('settings:dalton.discordChannelsRemoveLoginRequired');
    unmount();

    // 2. Login-mode admin: remove button shown, login-required notice absent
    h.isDaltonAuth = true;
    h.callerTier = 'admin';
    renderCard();

    expect(
      await screen.findByTestId('dalton-discord-channel-remove-100000000000000004'),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId('dalton-discord-channels-remove-login-required'),
    ).not.toBeInTheDocument();
  });
});
