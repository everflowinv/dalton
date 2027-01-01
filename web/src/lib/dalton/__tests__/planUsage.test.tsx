import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderWithProviders } from '@/test/utils';
import { modelGroups } from '@/lib/modelGroups';
import { payerResolver, type Payer } from '@/lib/modelPayer';
import { SERVER_KEY } from '@/lib/ownKey';
import { planTitle, type SubscriptionProvider } from '@/api/oauth';
import { codingPlanProviderOf, useCodingPlanUses } from '@/lib/dalton/KeyPlanMeter';
import { queryKeys } from '@/lib/queryKeys';
import i18n from '@/i18n';
import daltonEn from '@/locales/dalton/en-US.json';
import daltonZh from '@/locales/dalton/zh-CN.json';

const apiMocks = vi.hoisted(() => ({
  get: vi.fn(),
}));
vi.mock('@/api/client', async (original) => ({
  ...(await original<typeof import('@/api/client')>()),
  api: {
    ...(await original<typeof import('@/api/client')>()).api,
    get: apiMocks.get,
  },
}));

const oauthMocks = vi.hoisted(() => ({
  getOAuthStatus: vi.fn(),
  getSubscriptionUsage: vi.fn(),
}));

vi.mock('@/api/oauth', async (original) => ({
  ...(await original<typeof import('@/api/oauth')>()),
  ...oauthMocks,
}));
vi.mock('@/hooks/usePayerLabel', async () => {
  const { payerLabel } = await import('@/lib/modelPayer');
  const { useTranslation } = await import('react-i18next');
  return {
    usePayerLabel: () => {
      const { t } = useTranslation();
      return (payer: Payer) => payerLabel(t, payer, (p) => (p === 'acme-coding' ? 'Acme Coding Plan' : undefined));
    },
  };
});
vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => false }));
vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({ capabilityState: () => 'on', status: 'ready' }),
}));
vi.mock('@/hooks/useTeamCredentials', () => ({
  useTeamCredentials: () => ({ isPending: false, isError: false, managedByAdmin: false, showHint: false, canManage: true, allowDisconnect: true }),
}));
vi.mock('@/hooks/useClaudeCode', () => ({
  useClaudeCodeSetup: () => ({ setup: null, isLoading: false, unread: false }),
  useClaudeCodeStatus: () => ({ state: 'off', enabled: false, runsHere: false, saved: false, email: null, expiresAt: null, isLoading: false }),
  useClaudeCodeComputers: () => ({ computers: [], isLoading: false }),
}));
vi.mock('@/hooks/useClaudeCodeCustody', () => ({
  useClaudeCodeCustody: () => ({ custody: null, isLoading: false, unread: false }),
}));
vi.mock('@/hooks/useWorkspaceClaudeCode', () => ({
  useWorkspaceClaudeCode: () => ({}),
}));
vi.mock('@/hooks/useAllModels', () => ({ useAllModels: () => ({ models: {}, metadata: {} }) }));
vi.mock('@/hooks/useSlotDefaultModels', async (original) => ({
  ...(await original<typeof import('@/hooks/useSlotDefaultModels')>()),
  useDefaultModel: () => null,
}));
vi.mock('@/hooks/useProviderCatalog', () => ({
  useProviderCatalog: () => ({ catalog: [], keyGroups: [], planGroups: [], localEntries: [], placeOf: () => undefined, optionFor: () => null }),
}));
const providerList = vi.hoisted(() => ({
  current: [
    {
      provider: 'claude-oauth',
      display_name: 'Claude',
      access_type: 'oauth',
      state: 'connected',
      email: 'user@example.com',
      account_id: 'acct-claude',
      plan_name: 'Max',
    },
  ] as Array<Record<string, unknown>>,
}));
vi.mock('@/hooks/useConfiguredProviders', async (original) => {
  const actual = await original<typeof import('@/hooks/useConfiguredProviders')>();
  return {
    ...actual,
    useConfiguredProviders: () => ({
      providers: providerList.current,
      withdrawn: [],
      configuredSet: new Set(providerList.current.map((p) => String(p.provider))),
      statusLoading: false,
      statusError: false,
      isLoading: false,
    }),
  };
});
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ userId: 'u-1', logout: vi.fn() }),
}));
vi.mock('@/config/hostMode', async (original) => ({
  ...(await original<typeof import('@/config/hostMode')>()),
  HOST_MODE: 'oss',
  isPlatformMode: false,
}));

import { ChatInputModelMenu } from '@/components/ui/chat-input.modelMenu';
import { ModelAccessSection } from '@/pages/Settings/panels/ModelAccessSection';

const weekly = {
  account_id: null,
  five_hour: { used: 0.35, resets_at: '2099-01-01T00:00:00Z' },
  seven_day: { used: 0.62, resets_at: '2099-01-02T00:00:00Z' },
  limits: [],
  observed_at: new Date().toISOString(),
};

function openPicker(selectedModel: string, payers: Record<string, Payer>, groups: ReturnType<typeof modelGroups>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ChatInputModelMenu
          selectedModel={selectedModel}
          metadata={{
            'claude-sonnet': { display_name: 'Claude Sonnet', provider: 'anthropic' },
            'grok-test': { display_name: 'Grok Test', provider: 'xai' },
            'acme-model': { display_name: 'Acme Model', provider: 'acme-coding', access_type: 'coding_plan' },
          }}
          payers={payers}
          groups={groups}
          favorites={[selectedModel]}
          recent={[]}
          onToggleFavorite={vi.fn()}
          onSelectModel={vi.fn()}
          rowStatus={() => ({})}
          dropdownDirection="up"
          container={null}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByTitle('Select model'));
  return screen.getByRole('dialog');
}

describe('Dalton subscription plan usage UI', () => {
  beforeEach(() => {
    i18n.addResourceBundle('en-US', 'dalton', daltonEn, true, true);
    i18n.addResourceBundle('zh-CN', 'dalton', daltonZh, true, true);
    oauthMocks.getOAuthStatus.mockReset();
    oauthMocks.getSubscriptionUsage.mockReset();
    apiMocks.get.mockReset();
    providerList.current = [
      {
        provider: 'claude-oauth',
        display_name: 'Claude',
        access_type: 'oauth',
        state: 'connected',
        email: 'user@example.com',
        account_id: 'acct-claude',
        plan_name: 'Max',
      },
    ];
  });

  it('shows Claude usage in ModelAccessSection when connected', async () => {
    oauthMocks.getOAuthStatus.mockImplementation(async (provider: SubscriptionProvider) =>
      provider === 'claude-oauth'
        ? { connected: true, state: 'connected', account_id: 'acct-claude', plan_name: 'Max' }
        : { connected: false, state: 'disconnected', account_id: null, plan_name: null },
    );
    oauthMocks.getSubscriptionUsage.mockImplementation(async (provider: SubscriptionProvider) =>
      provider === 'claude-oauth' ? { ...weekly, account_id: 'acct-claude' } : null,
    );
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.features.list(), { features: [] });
    renderWithProviders(<ModelAccessSection />, { queryClient: qc });

    await waitFor(() => {
      const row = screen.getByText('Claude').closest('li') as HTMLElement;
      expect(row.querySelector('[data-usage-cell] [data-plan-window="five_hour"]')).toHaveTextContent('35%');
      expect(row.querySelector('[data-usage-cell] [data-plan-window="seven_day"]')).toHaveTextContent('62%');
      expect(row.querySelector('[data-usage-line] [aria-label]')?.getAttribute('aria-label')).toContain('from Claude.');
    });
    expect(oauthMocks.getSubscriptionUsage).toHaveBeenCalledWith('claude-oauth', undefined);
    expect(oauthMocks.getSubscriptionUsage).not.toHaveBeenCalledWith('xai-oauth', undefined);
    expect(oauthMocks.getSubscriptionUsage).not.toHaveBeenCalledWith('antigravity-oauth', undefined);
  });

  it('shows the provider name when usage fails in the model picker', async () => {
    oauthMocks.getOAuthStatus.mockResolvedValue({
      connected: true,
      state: 'connected',
      account_id: null,
      plan_name: null,
      source: 'team',
    });
    oauthMocks.getSubscriptionUsage.mockRejectedValue(new Error('502'));

    const payers: Record<string, Payer> = {
      'claude-sonnet': 'subscription:claude-oauth',
      'grok-test': 'subscription:xai-oauth',
    };
    const groups = modelGroups({
      models: {
        anthropic: { display_name: 'Anthropic', models: ['claude-sonnet'] },
        xai: { display_name: 'xAI', models: ['grok-test'] },
      },
      payers,
    });
    const dialog = openPicker('claude-sonnet', payers, groups);
    await waitFor(() => {
      expect(dialog.querySelector('[data-plan-meter]')).toHaveTextContent("Claude didn't report usage");
    });
  });

  it('shows team account usage in the model picker for a non-admin member with account_id null', async () => {
    oauthMocks.getOAuthStatus.mockResolvedValue({
      connected: true,
      state: 'connected',
      account_id: null,
      email: null,
      plan_type: null,
      plan_name: null,
      source: 'team',
    });
    oauthMocks.getSubscriptionUsage.mockResolvedValue(weekly);

    const payers: Record<string, Payer> = {
      'claude-sonnet': 'subscription:claude-oauth',
      'grok-test': 'subscription:xai-oauth',
    };
    const groups = modelGroups({
      models: {
        anthropic: { display_name: 'Anthropic', models: ['claude-sonnet'] },
        xai: { display_name: 'xAI', models: ['grok-test'] },
      },
      payers,
    });
    const dialog = openPicker('grok-test', payers, groups);
    await waitFor(() => {
      const meter = dialog.querySelector('[data-plan-meter]');
      expect(meter?.querySelector('[data-plan-window="five_hour"]')).toHaveTextContent('35%');
      expect(meter?.querySelector('[data-plan-window="seven_day"]')).toHaveTextContent('62%');
    });
    expect(oauthMocks.getSubscriptionUsage).toHaveBeenCalledWith('xai-oauth', undefined);
  });

  it('deduplicates planTitle when the real tier already contains the product name', () => {
    expect(planTitle('xai-oauth', 'SuperGrok Plus')).toBe('SuperGrok Plus');
    expect(planTitle('xai-oauth', 'SuperGrok')).toBe('SuperGrok');
    expect(planTitle('xai-oauth', null)).toBe('Grok');
    expect(planTitle('codex-oauth', 'Plus')).toBe('ChatGPT Plus');
    expect(planTitle('claude-oauth', 'Ultra')).toBe('Claude Ultra');
  });

  it('recognizes coding_plan models via real payerResolver for server_key, non-admin team key, and own key', () => {
    const meta = { provider: 'acme-coding', access_type: 'coding_plan' };
    const candidates = { 'acme-coding': { slugs: ['acme-coding'], shared: ['acme-coding'] } };

    const serverPayer = payerResolver({
      configured: [{ provider: 'acme-coding', display_name: 'Acme Coding Plan', access_type: 'coding_plan', masked_key: SERVER_KEY }],
      byokEnabled: true,
      keyCandidates: candidates,
      platform: null,
    })(meta, 'acme-coding');
    expect(serverPayer).toBe('server_key');

    const redactedTeamPayer = payerResolver({
      configured: [{ provider: 'acme-coding', display_name: 'Acme Coding Plan', access_type: 'coding_plan', source: 'team', masked_key: null }],
      byokEnabled: true,
      keyCandidates: candidates,
      platform: null,
    })(meta, 'acme-coding');
    expect(redactedTeamPayer).toBeUndefined();

    const ownPayer = payerResolver({
      configured: [{ provider: 'acme-coding', display_name: 'Acme Coding Plan', access_type: 'coding_plan', masked_key: 'sk-...1234' }],
      byokEnabled: true,
      keyCandidates: candidates,
      platform: null,
    })(meta, 'acme-coding');
    expect(ownPayer).toBe('subscription:acme-coding');

    const metaMap = { 'acme-model': meta };
    expect(codingPlanProviderOf(['acme-model'], metaMap)).toBe('acme-coding');
    expect(codingPlanProviderOf(['acme-model', 'other'], { ...metaMap, other: { provider: 'openai', access_type: 'api_key' } })).toBeNull();
  });

  it('takes the plan from the payer when a saved model keeps the metadata of the model it replaced', () => {
    const replaced = { 'acme-model': { provider: 'acme', access_type: 'api_key' } };
    expect(codingPlanProviderOf(['acme-model'], replaced, 'subscription:acme-coding')).toBe('acme-coding');
    const otherRegion = { 'acme-model': { provider: 'acme-coding', access_type: 'coding_plan' } };
    expect(codingPlanProviderOf(['acme-model'], otherRegion, 'subscription:acme-cn-coding')).toBe('acme-cn-coding');
    expect(codingPlanProviderOf(['acme-model'], replaced, 'subscription:muse-oauth')).toBeNull();
  });

  it('sends scope for personal/team coding plan reads and omits it for server/team rows inside personal view', async () => {
    apiMocks.get.mockResolvedValue({ data: weekly });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const clock = { locale: 'en-US', zone: 'UTC', now: Date.now() };
    function Probe() {
      useCodingPlanUses(
        [
          { provider: 'own-plan', display_name: 'Own Plan', access_type: 'coding_plan', masked_key: 'sk-...1' },
          { provider: 'srv-plan', display_name: 'Srv Plan', access_type: 'coding_plan', masked_key: SERVER_KEY },
          { provider: 'tm-plan', display_name: 'Tm Plan', access_type: 'coding_plan', source: 'team' },
        ],
        clock,
        'personal',
      );
      return null;
    }
    render(<QueryClientProvider client={qc}><Probe /></QueryClientProvider>);
    await waitFor(() => {
      expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/dalton/plan-usage/own-plan', { params: { scope: 'personal' } });
      expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/dalton/plan-usage/srv-plan', { params: undefined });
      expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/dalton/plan-usage/tm-plan', { params: undefined });
    });
  });

  it('shows key-based coding plan usage in the model picker when returned', async () => {
    apiMocks.get.mockResolvedValue({ data: weekly });
    const payers: Record<string, Payer> = {
      'acme-model': 'subscription:acme-coding',
    };
    const groups = modelGroups({
      models: {
        acme: { display_name: 'Acme', models: ['acme-model'] },
      },
      payers,
    });
    const dialog = openPicker('acme-model', payers, groups);
    await waitFor(() => {
      const meter = dialog.querySelector('[data-plan-meter]');
      expect(meter).toHaveTextContent('Acme Coding Plan');
      expect(meter?.querySelector('[data-plan-window="five_hour"]')).toHaveTextContent('35%');
      expect(meter?.querySelector('[data-plan-window="seven_day"]')).toHaveTextContent('62%');
    });
    expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/dalton/plan-usage/acme-coding', { params: undefined });
    expect(oauthMocks.getSubscriptionUsage).not.toHaveBeenCalled();
  });

  it('shows the payer name when key-based coding plan usage fails, and falls back when null', async () => {
    apiMocks.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/dalton/plan-usage/acme-coding') throw new Error('502');
      return { data: null };
    });
    const payers: Record<string, Payer> = {
      'acme-model': 'subscription:acme-coding',
    };
    const groups = modelGroups({
      models: {
        acme: { display_name: 'Acme', models: ['acme-model'] },
      },
      payers,
    });
    const dialog = openPicker('acme-model', payers, groups);
    await waitFor(() => {
      expect(dialog.querySelector('[data-plan-meter]')).toHaveTextContent("Acme Coding Plan didn't report usage");
    });

    cleanup();
    apiMocks.get.mockClear();
    apiMocks.get.mockResolvedValue({ data: null });
    const dialog2 = openPicker('acme-model', payers, groups);
    await waitFor(() => expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/dalton/plan-usage/acme-coding', { params: undefined }));
    expect(dialog2.querySelector('[data-plan-meter]')).toBeNull();
  });

  it('shows real tags, emails, and usage across all four rows in Settings, omitting empty tag and flagging full coding plan', async () => {
    providerList.current = [
      {
        provider: 'claude-oauth',
        display_name: 'Claude',
        access_type: 'oauth',
        state: 'connected',
        email: 'claude@example.com',
        account_id: 'acct-1',
        plan_name: 'Ultra',
      },
      {
        provider: 'antigravity-oauth',
        display_name: 'Google Antigravity',
        access_type: 'oauth',
        state: 'connected',
        email: 'ag@example.com',
        account_id: 'acct-2',
        plan_name: null,
      },
      {
        provider: 'xai-oauth',
        display_name: 'Grok',
        access_type: 'oauth',
        state: 'connected',
        email: 'grok@example.com',
        account_id: 'acct-3',
        plan_name: 'SuperGrok Plus',
      },
      {
        provider: 'acme-coding',
        display_name: 'Acme Coding Plan',
        access_type: 'coding_plan',
        state: 'connected',
        masked_key: 'server_key',
      },
    ];
    oauthMocks.getOAuthStatus.mockImplementation(async (provider: SubscriptionProvider) => {
      const found = providerList.current.find((r) => r.provider === provider);
      return found
        ? { connected: true, state: 'connected', account_id: found.account_id, plan_name: found.plan_name }
        : { connected: false, state: 'disconnected', account_id: null, plan_name: null };
    });
    oauthMocks.getSubscriptionUsage.mockImplementation(async (provider: SubscriptionProvider) => {
      if (provider === 'xai-oauth') {
        return { ...weekly, five_hour: null, account_id: 'acct-3' };
      }
      return { ...weekly, account_id: null };
    });
    apiMocks.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/dalton/plan-usage/acme-coding') {
        return {
          data: {
            ...weekly,
            seven_day: { used: 1, resets_at: '2099-01-02T00:00:00Z' },
            limits: [{ window: 'seven_day', until: '2099-01-02T00:00:00Z', family: null, reset_known: true }],
          },
        };
      }
      return { data: null };
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.features.list(), { features: [] });
    renderWithProviders(<ModelAccessSection />, { queryClient: qc });

    await waitFor(() => {
      const claudeRow = screen.getByText('Claude').closest('li') as HTMLElement;
      expect(claudeRow).toHaveTextContent('Ultra');
      expect(claudeRow).toHaveTextContent('claude@example.com');
      expect(claudeRow.querySelector('[data-usage-cell] [data-plan-window="five_hour"]')).toHaveTextContent('35%');

      const agRow = screen.getByText('Google Antigravity').closest('li') as HTMLElement;
      expect(agRow).toHaveTextContent('ag@example.com');
      expect(agRow).not.toHaveTextContent('Google AI Ultra');
      expect(agRow.querySelector('[data-usage-cell] [data-plan-window="seven_day"]')).toHaveTextContent('62%');

      const grokRow = screen.getByText('Grok').closest('li') as HTMLElement;
      expect(grokRow).toHaveTextContent('SuperGrok Plus');
      expect(grokRow).toHaveTextContent('grok@example.com');
      expect(grokRow.querySelector('[data-usage-cell] [data-plan-window="seven_day"]')).toHaveTextContent('62%');

      const keyRow = screen.getByText('Acme Coding Plan').closest('li') as HTMLElement;
      expect(keyRow.querySelector('[data-usage-cell] [data-plan-window="seven_day"]')).toHaveTextContent('100%');
      expect(keyRow).toHaveTextContent(/Limit reached|已达限额/);
      expect(keyRow.querySelector('[data-usage-cell] [aria-label]')?.getAttribute('aria-label')).toContain('from Acme Coding Plan.');
    });
  });
});
