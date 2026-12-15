import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import i18n from '@/i18n';
import type { DeploymentSettingsResponse } from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';

const mocks = vi.hoisted(() => ({
  fetchMock: vi.fn<() => Promise<DeploymentSettingsResponse>>(),
  updateMock: vi.fn(),
  identity: {
    status: 'ready' as const,
    isAdmin: true,
    isInternal: true,
    isSingleUserOss: false,
    authMode: 'dalton',
    isMultiUserAuth: true,
  },
  oauthSync: true,
  providers: [
    { provider: 'openai', display_name: 'OpenAI' },
    { provider: 'anthropic', display_name: 'Anthropic' },
    { provider: 'deepseek', display_name: 'DeepSeek' },
  ],
  providerCatalog: [
    { provider: 'openai', display_name: 'OpenAI', access_type: 'api_key', brand_key: 'openai', byok_eligible: true },
    { provider: 'anthropic', display_name: 'Anthropic', access_type: 'api_key', brand_key: 'anthropic', byok_eligible: true },
    { provider: 'deepseek', display_name: 'DeepSeek', access_type: 'api_key', brand_key: 'deepseek', byok_eligible: true },
    {
      provider: 'opencode-go',
      display_name: 'OpenCode Go',
      access_type: 'coding_plan',
      brand_key: 'opencode',
      byok_eligible: true,
      routes: ['opencode-go-responses', 'opencode-go-chat'],
    },
    {
      provider: 'minimax-coding',
      display_name: 'MiniMax Coding Plan',
      access_type: 'coding_plan',
      brand_key: 'minimax',
      byok_eligible: true,
      region_variants: [
        { provider: 'minimax-cn-coding', display_name: 'MiniMax Coding Plan (CN)', region: 'cn' },
      ],
    },
  ],
  catalogLoading: false,
  catalogError: false,
  catalogModels: [
    {
      model_key: 'gpt-4o-mini',
      display_name: 'GPT-4o mini',
      provider: 'openai',
      provider_display_name: 'OpenAI',
      provider_sdk: 'openai',
      dalton_meta: {},
      assist_fallback_eligible: true,
    },
    {
      model_key: 'deepseek-flash',
      display_name: 'DeepSeek Flash',
      provider: 'deepseek',
      provider_display_name: 'DeepSeek',
      provider_sdk: 'openai',
      dalton_meta: {},
      assist_fallback_eligible: true,
    },
    {
      model_key: 'claude-code-sonnet',
      display_name: 'Claude Code Sonnet',
      provider: 'anthropic',
      provider_display_name: 'Anthropic',
      provider_sdk: 'claude-code',
      dalton_meta: {},
      assist_fallback_eligible: false,
    },
    {
      model_key: 'claude-contributor-oauth',
      display_name: 'Contributor OAuth',
      provider: 'anthropic-oauth',
      provider_display_name: 'Anthropic OAuth',
      provider_sdk: 'anthropic',
      dalton_meta: { forbidden_for_roles: ['assist'] as string[] | boolean },
      assist_fallback_eligible: false,
    },
    {
      model_key: 'restricted-bool-model',
      display_name: 'Restricted Bool Model',
      provider: 'anthropic',
      provider_display_name: 'Anthropic',
      provider_sdk: 'anthropic',
      dalton_meta: { forbidden_for_roles: true as string[] | boolean },
      assist_fallback_eligible: false,
    },
  ],
}));

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => mocks.identity,
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    hasCapability: (cap: string) => cap === 'native_oauth_sync' && mocks.oauthSync,
  }),
}));

vi.mock('@/hooks/useModels', () => ({
  useModels: () => ({
    models: {
      provider_catalog: mocks.providerCatalog,
    },
  }),
}));

vi.mock('../../hooks/useProviderStatus', () => ({
  useProviderStatus: () => ({
    data: { providers: mocks.providers },
  }),
}));

vi.mock('../useTeamModelCatalog', () => ({
  useTeamModelCatalog: () => ({
    data: mocks.catalogLoading || mocks.catalogError
      ? undefined
      : { models: mocks.catalogModels, provider_variants: [] },
    isPending: mocks.catalogLoading,
    isError: mocks.catalogError,
  }),
}));

vi.mock('@/lib/dalton/deploymentCredentials', async () => {
  const actual = await vi.importActual<typeof import('@/lib/dalton/deploymentCredentials')>(
    '@/lib/dalton/deploymentCredentials',
  );
  return {
    ...actual,
    fetchDeploymentSettings: () => mocks.fetchMock(),
    updateDeploymentSettings: (payload: unknown) => mocks.updateMock(payload),
  };
});

import { TeamModelAdvancedCard } from '../TeamModelAdvancedCard';

function makeSettingsResponse(
  overrides: Partial<{
    revision: number;
    applied_revision: number;
    pending_apply: boolean;
    disabledProviders: Partial<DeploymentSettingsResponse['fields'][number]>;
    assistFallback: Partial<DeploymentSettingsResponse['fields'][number]>;
  }> = {},
): DeploymentSettingsResponse {
  const revision = overrides.revision ?? 7;
  return {
    profile: 'everflow',
    revision,
    applied_revision: overrides.applied_revision ?? revision,
    pending_apply: overrides.pending_apply ?? false,
    encryption_configured: true,
    redirect_uris: { google: '', feishu: '' },
    feishu_events_url: '',
    google_redirect_uri_eligible: true,
    google_redirect_uri_reason: null,
    fields: [
      {
        name: 'DALTON_DISABLED_PROVIDERS',
        section: 'general_policy',
        label_zh: '全局熔断禁用模型供应商列表',
        label_en: 'Globally Disabled Model Providers',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'text',
        requires_restart: 'none',
        test_kind: null,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
        ...overrides.disabledProviders,
      },
      {
        name: 'DALTON_ASSIST_FALLBACK_MODEL',
        section: 'general_policy',
        label_zh: '辅助任务兜底模型列表',
        label_en: 'Assist Task Fallback Models',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'text',
        requires_restart: 'none',
        test_kind: null,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
        ...overrides.assistFallback,
      },
    ],
  };
}

function renderCard(initialEntry = '/settings?tab=teamModels') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <TeamModelAdvancedCard />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...result, client };
}

describe('TeamModelAdvancedCard', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('en-US');
    mocks.catalogLoading = false;
    mocks.catalogError = false;
    mocks.fetchMock.mockReset().mockResolvedValue(makeSettingsResponse());
    mocks.updateMock.mockReset().mockResolvedValue({
      revision: 8,
      changed: [],
      pending_apply: false,
      warnings: [],
    });
  });

  it('starts collapsed under Advanced, includes routes & region variants via indexCatalog, and filters models strictly by team catalog metadata', async () => {
    renderCard();

    await screen.findByTestId('dalton-team-model-advanced-card');
    expect(screen.queryByTestId('select-DALTON_DISABLED_PROVIDERS')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('team-model-advanced-toggle'));
    const providerSelect = screen.getByTestId('select-DALTON_DISABLED_PROVIDERS') as HTMLSelectElement;
    const modelSelect = screen.getByTestId('select-DALTON_ASSIST_FALLBACK_MODEL') as HTMLSelectElement;

    // Routes and region_variants from indexCatalog() appear as provider options
    const providerOptionValues = [...providerSelect.options].map((o) => o.value);
    expect(providerOptionValues).toContain('opencode-go');
    expect(providerOptionValues).toContain('opencode-go-responses');
    expect(providerOptionValues).toContain('opencode-go-chat');
    expect(providerOptionValues).toContain('minimax-cn-coding');

    // Models are filtered strictly by backend assist_fallback_eligible (excludes forbidden_for_roles & Claude Code)
    const modelOptionValues = [...modelSelect.options].map((o) => o.value);
    expect(modelOptionValues).toContain('gpt-4o-mini');
    expect(modelOptionValues).toContain('deepseek-flash');
    expect(modelOptionValues).not.toContain('claude-code-sonnet');
    expect(modelOptionValues).not.toContain('claude-contributor-oauth');
    expect(modelOptionValues).not.toContain('restricted-bool-model');

    // Pick two providers (including a route) and save
    fireEvent.change(providerSelect, { target: { value: 'openai' } });
    fireEvent.change(providerSelect, { target: { value: 'opencode-go-responses' } });
    expect(screen.getByTestId('chip-DALTON_DISABLED_PROVIDERS-openai')).toBeInTheDocument();
    expect(screen.getByTestId('chip-DALTON_DISABLED_PROVIDERS-opencode-go-responses')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn'));
    await waitFor(() =>
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 7,
        values: { DALTON_DISABLED_PROVIDERS: 'openai,opencode-go-responses' },
      }),
    );

    // Pick two fallback models in priority order and save
    fireEvent.change(modelSelect, { target: { value: 'deepseek-flash' } });
    fireEvent.change(modelSelect, { target: { value: 'gpt-4o-mini' } });
    fireEvent.click(screen.getByTestId('save-DALTON_ASSIST_FALLBACK_MODEL-btn'));
    await waitFor(() =>
      expect(mocks.updateMock).toHaveBeenLastCalledWith({
        expected_revision: 7,
        values: { DALTON_ASSIST_FALLBACK_MODEL: 'deepseek-flash,gpt-4o-mini' },
      }),
    );
  });

  it('shows loading state in assist fallback selector while team model catalog is pending', async () => {
    mocks.catalogLoading = true;
    renderCard('/settings?tab=teamModels#dalton-team-model-advanced');

    const modelSelect = (await screen.findByTestId(
      'select-DALTON_ASSIST_FALLBACK_MODEL',
    )) as HTMLSelectElement;
    expect(modelSelect).toBeDisabled();
    expect(modelSelect.options[0].textContent).toContain('Loading team model catalog');
  });

  it('supports removing saved chips, restoring default, and respecting env-locked readonly state', async () => {
    mocks.fetchMock.mockResolvedValue(
      makeSettingsResponse({
        disabledProviders: {
          configured: true,
          source: 'saved',
          readonly: false,
          value: 'openai,deepseek',
        },
        assistFallback: {
          configured: true,
          source: 'env',
          readonly: true,
          value: 'gpt-4o-mini',
        },
      }),
    );

    renderCard('/settings?tab=teamModels#dalton-team-model-advanced');
    await screen.findByTestId('chip-DALTON_DISABLED_PROVIDERS-openai');

    expect(screen.getByTestId('env-locked-notice-DALTON_ASSIST_FALLBACK_MODEL')).toBeInTheDocument();
    expect(screen.getByTestId('select-DALTON_ASSIST_FALLBACK_MODEL')).toBeDisabled();
    expect(screen.queryByTestId('remove-DALTON_ASSIST_FALLBACK_MODEL-gpt-4o-mini')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('remove-DALTON_DISABLED_PROVIDERS-openai'));
    fireEvent.click(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn'));
    await waitFor(() =>
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 7,
        values: { DALTON_DISABLED_PROVIDERS: 'deepseek' },
      }),
    );

    fireEvent.click(screen.getByTestId('clear-DALTON_DISABLED_PROVIDERS-btn'));
    await waitFor(() =>
      expect(mocks.updateMock).toHaveBeenLastCalledWith({
        expected_revision: 7,
        values: { DALTON_DISABLED_PROVIDERS: null },
      }),
    );
  });

  it('blocks stale drafts when server revision advances and fences both save and restore default', async () => {
    const rev7 = makeSettingsResponse({
      revision: 7,
      disabledProviders: {
        configured: true,
        source: 'saved',
        readonly: false,
        value: 'openai',
      },
    });
    const rev8 = makeSettingsResponse({
      revision: 8,
      disabledProviders: {
        configured: true,
        source: 'saved',
        readonly: false,
        value: 'openai,deepseek',
      },
    });
    mocks.fetchMock.mockResolvedValueOnce(rev7).mockResolvedValue(rev8);

    const { client } = renderCard('/settings?tab=teamModels#dalton-team-model-advanced');
    await screen.findByTestId('chip-DALTON_DISABLED_PROVIDERS-openai');

    // Admin A starts editing on v7
    fireEvent.change(screen.getByTestId('select-DALTON_DISABLED_PROVIDERS'), {
      target: { value: 'anthropic' },
    });
    expect(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn')).not.toBeDisabled();

    // Admin B saves v8 and A's query refreshes to v8
    await act(async () => {
      await client.invalidateQueries({ queryKey: queryKeys.dalton.deploymentSettings() });
    });

    await screen.findByTestId('DALTON_DISABLED_PROVIDERS-stale-draft-notice');
    expect(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn')).toBeDisabled();
    expect(screen.getByTestId('clear-DALTON_DISABLED_PROVIDERS-btn')).toBeDisabled();

    // Rebasing allows saving on v8
    fireEvent.click(screen.getByTestId('DALTON_DISABLED_PROVIDERS-rebase-draft-btn'));
    expect(screen.queryByTestId('DALTON_DISABLED_PROVIDERS-stale-draft-notice')).not.toBeInTheDocument();
    expect(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn')).not.toBeDisabled();
    expect(screen.getByTestId('clear-DALTON_DISABLED_PROVIDERS-btn')).not.toBeDisabled();

    fireEvent.click(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn'));
    await waitFor(() =>
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 8,
        values: { DALTON_DISABLED_PROVIDERS: 'openai,anthropic' },
      }),
    );
  });

  it('waits for post-save GET confirmation when pending_apply is true before showing saved-and-active notice', async () => {
    await i18n.changeLanguage('zh-CN');
    const rev7 = makeSettingsResponse({ revision: 7, applied_revision: 7, pending_apply: false });
    const rev8Pending = makeSettingsResponse({
      revision: 8,
      applied_revision: 7,
      pending_apply: true,
      disabledProviders: { configured: true, source: 'saved', readonly: false, value: 'openai' },
    });
    const rev8Applied = makeSettingsResponse({
      revision: 8,
      applied_revision: 8,
      pending_apply: false,
      disabledProviders: { configured: true, source: 'saved', readonly: false, value: 'openai' },
    });
    mocks.fetchMock
      .mockResolvedValueOnce(rev7)
      .mockResolvedValueOnce(rev8Pending)
      .mockResolvedValue(rev8Applied);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 8,
      changed: ['DALTON_DISABLED_PROVIDERS'],
      pending_apply: true,
      warnings: [],
    });

    renderCard('/settings?tab=teamModels#dalton-team-model-advanced');
    await screen.findByTestId('select-DALTON_DISABLED_PROVIDERS');

    fireEvent.change(screen.getByTestId('select-DALTON_DISABLED_PROVIDERS'), {
      target: { value: 'openai' },
    });
    fireEvent.click(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn'));

    // While pending_apply is true, notice must NOT say "已生效"
    const notice = await screen.findByTestId('team-model-advanced-notice');
    expect(notice).not.toHaveTextContent('已生效');
    expect(screen.getByTestId('team-model-advanced-pending-apply-banner')).toBeInTheDocument();

    // Refresh confirms applied_revision=8 & pending_apply=false -> transitions to success notice
    fireEvent.click(screen.getByTestId('team-model-advanced-pending-refresh-btn'));
    await waitFor(() => {
      expect(screen.queryByTestId('team-model-advanced-pending-apply-banner')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('team-model-advanced-notice')).toHaveTextContent(
      '已加密保存并生效（当前版本 v8）',
    );
  });

  it('preserves drafts for both fields when refreshing after a 409 revision_conflict so admin can discard or rebase each', async () => {
    const rev7 = makeSettingsResponse({ revision: 7, applied_revision: 7, pending_apply: false });
    const rev8 = makeSettingsResponse({
      revision: 8,
      applied_revision: 8,
      pending_apply: false,
      disabledProviders: { configured: true, source: 'saved', readonly: false, value: 'deepseek' },
    });
    mocks.fetchMock.mockResolvedValueOnce(rev7).mockResolvedValue(rev8);
    mocks.updateMock.mockRejectedValueOnce(
      new ApiError('conflict', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { code: 'revision_conflict', current_revision: 8 },
      }),
    );

    renderCard('/settings?tab=teamModels#dalton-team-model-advanced');
    await screen.findByTestId('select-DALTON_DISABLED_PROVIDERS');

    // Admin A edits BOTH fields on v7
    fireEvent.change(screen.getByTestId('select-DALTON_DISABLED_PROVIDERS'), {
      target: { value: 'openai' },
    });
    fireEvent.change(screen.getByTestId('select-DALTON_ASSIST_FALLBACK_MODEL'), {
      target: { value: 'gpt-4o-mini' },
    });

    // Save hits 409 conflict
    fireEvent.click(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn'));
    const refreshBtn = await screen.findByTestId('team-model-advanced-conflict-refresh-btn');

    // Clicking refresh fetches v8 WITHOUT clearing either field's draft
    fireEvent.click(refreshBtn);

    await screen.findByTestId('DALTON_DISABLED_PROVIDERS-stale-draft-notice');
    expect(screen.getByTestId('DALTON_ASSIST_FALLBACK_MODEL-stale-draft-notice')).toBeInTheDocument();
    expect(screen.getByTestId('chip-DALTON_DISABLED_PROVIDERS-openai')).toBeInTheDocument();
    expect(screen.getByTestId('chip-DALTON_ASSIST_FALLBACK_MODEL-gpt-4o-mini')).toBeInTheDocument();
    expect(screen.getByTestId('save-DALTON_DISABLED_PROVIDERS-btn')).toBeDisabled();
    expect(screen.getByTestId('save-DALTON_ASSIST_FALLBACK_MODEL-btn')).toBeDisabled();

    // Discard one field reverts it to v8 while keeping the other field's draft intact
    fireEvent.click(screen.getByTestId('DALTON_DISABLED_PROVIDERS-discard-draft-btn'));
    expect(screen.queryByTestId('DALTON_DISABLED_PROVIDERS-stale-draft-notice')).not.toBeInTheDocument();
    expect(screen.getByTestId('chip-DALTON_DISABLED_PROVIDERS-deepseek')).toBeInTheDocument();
    expect(screen.getByTestId('chip-DALTON_ASSIST_FALLBACK_MODEL-gpt-4o-mini')).toBeInTheDocument();
  });
});
