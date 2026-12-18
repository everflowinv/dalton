import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, renderHook, screen } from '@testing-library/react';
import { createElement, type ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import type { CapabilityState } from '@/hooks/useCapabilities';
import { subscriptionPayer } from '@/lib/modelPayer';
import { SERVER_KEY } from '@/lib/ownKey';
import {
  apiKeysQueryKey,
  CredentialScopeProvider,
  oauthStatusQueryKey,
} from '@/lib/dalton/credentialRoutes';

const h = vi.hoisted(() => ({
  isDaltonBuild: true,
  isDaltonAuth: false,
  nativeOAuthState: 'on' as CapabilityState,
  claudeLifecycle: 'active' as 'active' | 'ending' | 'legacy',
  getUserApiKeys: vi.fn(async () => ({ byok_enabled: true, providers: [] as Record<string, unknown>[] })),
  deleteUserApiKey: vi.fn(async () => ({})),
  getOAuthStatus: vi.fn(async () => ({ connected: false, state: 'disconnected' })),
  disconnectOAuth: vi.fn(async () => undefined),
  storedPreferences: {
    model_preference: {
      preferred_model: 'gpt-5',
      fallback_models: ['gpt-5', 'claude-sonnet'],
    },
    other_preference: {
      starred_models: ['gpt-5', 'claude-sonnet'],
    },
  } as Record<string, unknown>,
  updatePreferencesMutateAsync: vi.fn(async () => ({})),
  configuredProviders: [] as Array<{ provider: string; access_type?: string }>,
}));

vi.mock('@/config/brand', () => ({
  get isDaltonBuild() {
    return h.isDaltonBuild;
  },
  DALTON_PROFILE: 'everflow' as const,
  isCoreProfileBuild: false,
  BRAND_NAME: 'Everflow',
  BRAND_MARK: 'everflow',
}));

vi.mock('@/config/daltonAuth', () => ({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
  getIsDaltonAuth: () => h.isDaltonAuth,
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilityState: (id: string) => (id === 'native_oauth_sync' ? h.nativeOAuthState : 'off'),
    status: 'ready',
  }),
}));

vi.mock('@/hooks/useClaudeSignInEnd', () => ({
  useClaudeSignInLifecycle: () => h.claudeLifecycle,
}));

vi.mock('@/hooks/useProviderCatalog', () => ({
  useProviderCatalog: () => ({
    entryFor: (provider: string) =>
      provider === 'z-ai-coding' ? { display_name: 'GLM Coding Plan' } : undefined,
    connectionOf: (provider: string) => provider,
    optionFor: () => null,
  }),
}));

vi.mock('@/api/model', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/model')>()),
  getUserApiKeys: (...args: unknown[]) => h.getUserApiKeys(...(args as [])),
  deleteUserApiKey: (...args: unknown[]) => h.deleteUserApiKey(...(args as [])),
}));

vi.mock('@/api/oauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/oauth')>()),
  getOAuthStatus: (...args: unknown[]) => h.getOAuthStatus(...(args as [])),
  disconnectOAuth: (...args: unknown[]) => h.disconnectOAuth(...(args as [])),
}));

vi.mock('@/hooks/useStoredPreferences', () => ({
  useReadStoredPreferences: () => async () => h.storedPreferences,
}));

vi.mock('@/hooks/useUpdatePreferences', () => ({
  useUpdatePreferences: () => ({ mutateAsync: h.updatePreferencesMutateAsync }),
}));

vi.mock('@/hooks/useModels', () => ({
  useModels: () => ({
    models: {
      model_metadata: {
        'gpt-5': { provider: 'openai', access_type: 'api_key' },
        'claude-sonnet': { provider: 'anthropic', access_type: 'api_key' },
      },
      key_candidates: {
        openai: { slugs: ['openai'], shared: ['openai'] },
        anthropic: { slugs: ['anthropic'], shared: ['anthropic'] },
      },
    },
  }),
}));

vi.mock('@/hooks/useConfiguredProviders', () => ({
  useConfiguredProviders: () => ({
    providers: h.configuredProviders,
    configuredSet: new Set(h.configuredProviders.map((p) => p.provider)),
  }),
}));

import { usePayerLabel } from '@/hooks/usePayerLabel';
import { useRemoveAccess } from '@/hooks/useModelAccessActions';
import {
  customEndpointConnectState,
  formatPersonalOrTeamPayerLabel,
  hasModelPricing,
  isPersonalApiKeyProviderFromCache,
  PERSONAL_MODEL_ACCESS_PATH,
  resolveCustomProviderBackNavigation,
  resolveCustomProviderConnectAccess,
  withCredentialScopeState,
} from '../personalCredentials';
import { PersonalCredsSetupHint } from '../PersonalCredsSetupHint';

function makeQueryWrapper(client: QueryClient, scope?: 'personal' | 'team') {
  return ({ children }: { children: ReactNode }) =>
    createElement(
      QueryClientProvider,
      { client },
      scope ? createElement(CredentialScopeProvider, { scope }, children) : children,
    );
}

describe('usePayerLabel personal/team provenance badges', () => {
  beforeEach(() => {
    h.isDaltonBuild = true;
    h.isDaltonAuth = false;
    h.nativeOAuthState = 'on';
    h.claudeLifecycle = 'active';
  });

  it('formats all four personal/team credential scopes and preserves upstream copy when credentialScope is absent', () => {
    const t = i18n.t.bind(i18n);
    expect(formatPersonalOrTeamPayerLabel(t, subscriptionPayer('codex-oauth'), 'ChatGPT plan', 'personal')).toBe('Personal sub');
    expect(formatPersonalOrTeamPayerLabel(t, subscriptionPayer('codex-oauth'), 'ChatGPT plan', 'team')).toBe('Team sub');
    expect(formatPersonalOrTeamPayerLabel(t, 'own_key', 'Your key', 'personal')).toBe('Personal key');
    expect(formatPersonalOrTeamPayerLabel(t, 'own_key', 'Your key', 'team')).toBe('Team key');
    expect(formatPersonalOrTeamPayerLabel(t, 'server_key', 'Server key', 'team')).toBe('Team key');
    expect(formatPersonalOrTeamPayerLabel(t, 'credits', 'LangAlpha credits', 'team')).toBe('LangAlpha credits');
    expect(formatPersonalOrTeamPayerLabel(t, subscriptionPayer('codex-oauth'), 'ChatGPT plan', null)).toBe('ChatGPT plan');
    expect(formatPersonalOrTeamPayerLabel(t, 'own_key', 'Your key', undefined)).toBe('Your key');

    // Without cached scope (single-user / upstream), usePayerLabel keeps upstream wording verbatim
    const { result } = renderHook(() => usePayerLabel());
    expect(result.current(subscriptionPayer('codex-oauth'))).toBe('ChatGPT plan');
    expect(result.current('own_key')).toBe('Your key');
    expect(result.current('server_key')).toBe('Server key');

    h.claudeLifecycle = 'legacy';
    const { result: legacyResult } = renderHook(() => usePayerLabel());
    expect(legacyResult.current(subscriptionPayer('claude-oauth'))).toBe('Claude plan (legacy)');
  });

  it('infers personal/team provenance from the React Query credential cache in multi-user mode', () => {
    h.isDaltonAuth = true;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(oauthStatusQueryKey('codex'), { connected: true, state: 'connected' });
    client.setQueryData(oauthStatusQueryKey('claude'), { connected: true, state: 'connected', source: 'team' });
    client.setQueryData(apiKeysQueryKey(), {
      byok_enabled: true,
      providers: [
        { provider: 'openai', display_name: 'OpenAI', access_type: 'api_key', has_key: true, masked_key: 'sk-...1111', base_url: null },
        { provider: 'z-ai-coding', display_name: 'GLM Coding Plan', access_type: 'coding_plan', has_key: true, masked_key: null, base_url: null, source: 'team' },
      ],
    });

    const { result } = renderHook(() => usePayerLabel(), { wrapper: makeQueryWrapper(client) });
    expect(result.current(subscriptionPayer('codex-oauth'))).toBe('Personal sub');
    expect(result.current(subscriptionPayer('claude-oauth'))).toBe('Team sub');
    expect(result.current(subscriptionPayer('z-ai-coding'))).toBe('Team sub');
    expect(result.current('own_key')).toBe('Personal key');
    expect(result.current(subscriptionPayer('claude-code'))).toBe('Claude Code');

    // Team-only API keys infer Team key
    client.setQueryData(apiKeysQueryKey(), {
      byok_enabled: true,
      providers: [
        { provider: 'openai', display_name: 'OpenAI', access_type: 'api_key', has_key: true, masked_key: null, base_url: null, source: 'team' },
      ],
    });
    const { result: teamKeyResult } = renderHook(() => usePayerLabel(), { wrapper: makeQueryWrapper(client) });
    expect(teamKeyResult.current('own_key')).toBe('Team key');

    // Single-user mode ignores cache scope and keeps upstream copy
    h.isDaltonAuth = false;
    const { result: ossResult } = renderHook(() => usePayerLabel(), { wrapper: makeQueryWrapper(client) });
    expect(ossResult.current(subscriptionPayer('codex-oauth'))).toBe('ChatGPT plan');
    expect(ossResult.current('own_key')).toBe('Your key');
  });
});

describe('useRemoveAccess in personal scope preserves team-backed model preferences', () => {
  beforeEach(() => {
    h.isDaltonAuth = true;
    h.getUserApiKeys.mockReset();
    h.deleteUserApiKey.mockReset();
    h.deleteUserApiKey.mockResolvedValue({});
    h.updatePreferencesMutateAsync.mockReset();
    h.updatePreferencesMutateAsync.mockResolvedValue({});
    h.configuredProviders = [{ provider: 'openai', access_type: 'api_key' }];
    h.storedPreferences = {
      model_preference: {
        preferred_model: 'gpt-5',
        fallback_models: ['gpt-5', 'claude-sonnet'],
      },
      other_preference: {
        starred_models: ['gpt-5', 'claude-sonnet'],
      },
    };
  });

  it('skips pruning preferences when removing a personal key whose provider is still served by a team key', async () => {
    h.getUserApiKeys.mockResolvedValue({
      byok_enabled: true,
      providers: [
        { provider: 'openai', has_key: true, source: 'team' },
        { provider: 'anthropic', has_key: true, source: 'team' },
      ],
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useRemoveAccess(), {
      wrapper: makeQueryWrapper(client, 'personal'),
    });

    await result.current({
      provider: 'openai',
      display_name: 'OpenAI',
      access_type: 'api_key',
      masked_key: 'sk-...1111',
    });

    expect(h.deleteUserApiKey).toHaveBeenCalledWith('openai');
    expect(h.getUserApiKeys).toHaveBeenCalledTimes(1);
    // Team OpenAI key still serves gpt-5 -> defaults/favorites/fallbacks remain untouched
    expect(h.updatePreferencesMutateAsync).not.toHaveBeenCalled();
  });

  it('prunes models that have no team fallback while keeping models served by remaining team keys', async () => {
    h.getUserApiKeys.mockResolvedValue({
      byok_enabled: true,
      providers: [
        { provider: 'openai', has_key: false },
        { provider: 'anthropic', has_key: true, source: 'team' },
      ],
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useRemoveAccess(), {
      wrapper: makeQueryWrapper(client, 'personal'),
    });

    await result.current({
      provider: 'openai',
      display_name: 'OpenAI',
      access_type: 'api_key',
      masked_key: 'sk-...1111',
    });

    expect(h.deleteUserApiKey).toHaveBeenCalledWith('openai');
    expect(h.updatePreferencesMutateAsync).toHaveBeenCalledTimes(1);
    const patch = (h.updatePreferencesMutateAsync.mock.calls[0] as unknown as [{
      model_preference?: Record<string, unknown>;
      other_preference?: Record<string, unknown>;
    }])[0];
    expect(patch.model_preference?.preferred_model).toBeNull();
    expect(patch.other_preference?.starred_models).toEqual(['claude-sonnet']);
    expect(patch.model_preference?.fallback_models).toEqual(['claude-sonnet']);
  });
});

describe('PersonalCredsSetupHint', () => {
  beforeEach(() => {
    h.isDaltonBuild = true;
    h.nativeOAuthState = 'on';
  });

  it('shows the subscription + key hint when Dalton build, teamAvailable=true, and native_oauth_sync=on', () => {
    render(<PersonalCredsSetupHint teamAvailable />);
    expect(screen.getByTestId('personal-creds-setup-hint')).toHaveTextContent(
      'You can add your own API keys or subscriptions anytime in Settings → Model.',
    );
  });

  it('shows the keys-only hint when native_oauth_sync is off', () => {
    h.nativeOAuthState = 'off';
    render(<PersonalCredsSetupHint teamAvailable />);
    expect(screen.getByTestId('personal-creds-setup-hint')).toHaveTextContent(
      'You can add your own API keys anytime in Settings → Model.',
    );
  });

  it('renders nothing when teamAvailable is false', () => {
    const { container } = render(<PersonalCredsSetupHint teamAvailable={false} />);
    expect(container.firstChild).toBeNull();
  });

  it('renders nothing outside Dalton builds', () => {
    h.isDaltonBuild = false;
    const { container } = render(<PersonalCredsSetupHint teamAvailable />);
    expect(container.firstChild).toBeNull();
  });
});

describe('custom endpoint access & unpriced personal API key helpers', () => {
  it('resolves CustomProviderConnect access and route state across personal, team, and single-user modes', () => {
    expect(resolveCustomProviderConnectAccess('personal', true, false, true)).toEqual({
      blockedByTeamAdmin: false,
      isPersonalEndpoint: true,
    });
    expect(resolveCustomProviderConnectAccess('team', true, false, true)).toEqual({
      blockedByTeamAdmin: true,
      isPersonalEndpoint: false,
    });
    expect(resolveCustomProviderConnectAccess(undefined, true, false, true)).toEqual({
      blockedByTeamAdmin: true,
      isPersonalEndpoint: false,
    });
    expect(resolveCustomProviderConnectAccess(undefined, false, true, false)).toEqual({
      blockedByTeamAdmin: false,
      isPersonalEndpoint: false,
    });
    expect(customEndpointConnectState(true)).toEqual({
      method: 'api_key',
      isCustom: true,
      credentialScope: 'personal',
    });
    expect(customEndpointConnectState(false)).toEqual({
      method: 'api_key',
      isCustom: true,
    });
    expect(resolveCustomProviderBackNavigation({ credentialScope: 'personal' }, 'personal', true)).toEqual({
      to: PERSONAL_MODEL_ACCESS_PATH,
    });
    expect(resolveCustomProviderBackNavigation({ list: 'api_key', credentialScope: 'personal' }, 'personal', true)).toEqual({
      to: '/setup/provider',
      state: { list: 'api_key', answering: undefined, credentialScope: 'personal' },
    });
    expect(withCredentialScopeState({ list: 'api_key' }, 'personal')).toEqual({
      list: 'api_key',
      credentialScope: 'personal',
    });
    expect(withCredentialScopeState({ list: 'api_key' }, undefined)).toEqual({
      list: 'api_key',
    });
  });

  it('detects pricing and conservatively identifies personal API-key providers from cache', () => {
    expect(hasModelPricing({ pricing: { input: 1, output: 2 } })).toBe(true);
    expect(hasModelPricing(undefined, { pricing: { input: 0, output: 0 } })).toBe(true);
    expect(hasModelPricing({ pricing: { input: 1 } }, {})).toBe(false);

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(apiKeysQueryKey(), {
      byok_enabled: true,
      providers: [
        { provider: 'openai', access_type: 'api_key', has_key: true, masked_key: 'sk-...1111' },
        { provider: 'anthropic', access_type: 'api_key', has_key: true, source: 'team' },
        { provider: 'deepseek', access_type: 'api_key', has_key: true, masked_key: SERVER_KEY },
        { provider: 'z-ai-coding', access_type: 'coding_plan', has_key: true, masked_key: 'sk-...2222' },
        { provider: 'my-gw', access_type: 'api_key', is_custom: true, has_key: true, masked_key: 'sk-...9999' },
      ],
    });

    const apiKeyEntry = { access_type: 'api_key' as const };
    expect(isPersonalApiKeyProviderFromCache(client, 'openai', apiKeyEntry, false, undefined, true)).toBe(true);
    expect(isPersonalApiKeyProviderFromCache(client, 'openai', apiKeyEntry, false, 'team', true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'anthropic', apiKeyEntry, false, undefined, true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'deepseek', apiKeyEntry, false, undefined, true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'z-ai-coding', { access_type: 'coding_plan' }, false, undefined, true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'codex-oauth', { access_type: 'oauth' }, false, 'personal', true)).toBe(false);
    // Custom endpoints are never labeled (entry=null or is_custom=true)
    expect(isPersonalApiKeyProviderFromCache(client, 'my-gw', null, false, 'personal', true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'my-gw', apiKeyEntry, false, 'personal', true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'unknown-provider', apiKeyEntry, false, undefined, true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(client, 'openai', apiKeyEntry, false, 'personal', false)).toBe(false);
    // Missing cache always returns false, even under personal scope
    const emptyClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    expect(isPersonalApiKeyProviderFromCache(emptyClient, 'openai', apiKeyEntry, false, 'personal', true)).toBe(false);
    expect(isPersonalApiKeyProviderFromCache(undefined, 'openai', apiKeyEntry, false, 'personal', true)).toBe(false);
  });
});
