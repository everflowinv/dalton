import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderHook, waitFor } from '@testing-library/react';
import { createElement, type ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const h = vi.hoisted(() => ({
  isDaltonAuth: true,
  get: vi.fn(async (_url: string) => ({ data: {} as Record<string, unknown> })),
  post: vi.fn(async (_url: string, _body?: unknown) => ({ data: {} as Record<string, unknown> })),
  put: vi.fn(async (_url: string, _body?: unknown) => ({ data: {} as Record<string, unknown> })),
  delete: vi.fn(async (_url: string) => ({ data: {} as Record<string, unknown> })),
}));

vi.mock('@/config/daltonAuth', () => ({
  getIsDaltonAuth: () => h.isDaltonAuth,
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilityState: () => 'on',
    status: 'ready',
  }),
}));

vi.mock('@/api/client', () => ({
  api: {
    get: h.get,
    post: h.post,
    put: h.put,
    delete: h.delete,
  },
}));

import {
  disconnectOAuth,
  getOAuthStatus,
  initiateAntigravityOAuth,
  initiateDevice,
  pollAntigravityOAuth,
  pollDevice,
  submitAntigravityCallback,
} from '../oauth';
import {
  initiateClaudeOAuth,
  submitClaudeCallback,
} from '@/lib/dalton/claudeOAuth';
import {
  deleteUserApiKey,
  getUserApiKeys,
  testApiKey,
  updateUserApiKeys,
} from '../model';
import {
  apiKeysQueryKey,
  canDisconnectConfiguredProvider,
  CredentialScopeProvider,
  isTeamSourcedProvider,
  oauthStatusQueryKey,
} from '@/lib/dalton/credentialRoutes';
import { useConfiguredProviders } from '@/hooks/useConfiguredProviders';
import { useRemoveAccess } from '@/hooks/useModelAccessActions';

function makeWrapper(scope?: 'team' | 'personal') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: ReactNode }) =>
    createElement(
      QueryClientProvider,
      { client },
      scope ? createElement(CredentialScopeProvider, { scope }, children) : children,
    );
}

describe('credential route scoping (Step 2a R3)', () => {
  beforeEach(() => {
    h.isDaltonAuth = true;
    h.get.mockReset();
    h.get.mockImplementation(async () => ({ data: {} }));
    h.post.mockReset();
    h.post.mockImplementation(async () => ({ data: {} }));
    h.put.mockReset();
    h.put.mockImplementation(async () => ({ data: {} }));
    h.delete.mockReset();
    h.delete.mockImplementation(async () => ({ data: {} }));
  });

  it('keeps default (unscoped) general reads & writes on upstream personal routes even under multi-user Dalton auth', async () => {
    await getUserApiKeys();
    await getOAuthStatus('codex-oauth');
    await getOAuthStatus('claude-oauth');
    await getOAuthStatus('antigravity-oauth');
    await getOAuthStatus('muse-oauth');
    await getOAuthStatus('xai-oauth');

    expect(h.get.mock.calls.map((c) => c[0])).toEqual([
      '/api/v1/users/me/api-keys',
      '/api/v1/oauth/codex/status',
      '/api/v1/oauth/claude/status',
      '/api/v1/oauth/antigravity/status',
      '/api/v1/oauth/muse/status',
      '/api/v1/oauth/xai/status',
    ]);

    await updateUserApiKeys({ api_keys: { 'my-custom': 'sk-1' } });
    await testApiKey('my-custom', 'sk-1', 'https://gw.example/v1');
    await deleteUserApiKey('my-custom');
    expect(h.put).toHaveBeenCalledWith('/api/v1/users/me/api-keys', { api_keys: { 'my-custom': 'sk-1' } });
    expect(h.post).toHaveBeenCalledWith('/api/v1/keys/test', {
      provider: 'my-custom',
      api_key: 'sk-1',
      base_url: 'https://gw.example/v1',
    });
    expect(h.delete).toHaveBeenCalledWith('/api/v1/users/me/api-keys/my-custom');
  });

  it('routes explicit team scope calls to admin team-credentials endpoints under multi-user Dalton auth', async () => {
    await getUserApiKeys('team');
    await getOAuthStatus('codex-oauth', 'team');
    await getOAuthStatus('claude-oauth', 'team');
    await getOAuthStatus('antigravity-oauth', 'team');
    await getOAuthStatus('muse-oauth', 'team');
    await getOAuthStatus('xai-oauth', 'team');

    expect(h.get.mock.calls.map((c) => c[0])).toEqual([
      '/api/v1/dalton/team-credentials/api-keys',
      '/api/v1/dalton/team-credentials/oauth/codex/status',
      '/api/v1/dalton/team-credentials/oauth/claude/status',
      '/api/v1/dalton/team-credentials/oauth/antigravity/status',
      '/api/v1/dalton/team-credentials/oauth/muse/status',
      '/api/v1/dalton/team-credentials/oauth/xai/status',
    ]);

    await initiateDevice('codex-oauth', 'team');
    await pollDevice('muse-oauth', 'team');
    await initiateClaudeOAuth('team');
    await submitClaudeCallback('code#state', 'team');
    await initiateAntigravityOAuth('team');
    await pollAntigravityOAuth('team');
    await submitAntigravityCallback('http://localhost:51121/oauth-callback?code=c&state=s', 'team');
    await testApiKey('openai', 'sk-team', undefined, undefined, undefined, 'team');

    expect(h.post.mock.calls.map((c) => c[0])).toEqual([
      '/api/v1/dalton/team-credentials/oauth/codex/device/initiate',
      '/api/v1/dalton/team-credentials/oauth/muse/device/poll',
      '/api/v1/dalton/team-credentials/oauth/claude/initiate',
      '/api/v1/dalton/team-credentials/oauth/claude/callback',
      '/api/v1/dalton/team-credentials/oauth/antigravity/initiate',
      '/api/v1/dalton/team-credentials/oauth/antigravity/poll',
      '/api/v1/dalton/team-credentials/oauth/antigravity/callback',
      '/api/v1/dalton/team-credentials/keys/test',
    ]);

    await updateUserApiKeys({ api_keys: { openai: 'sk-team' } }, 'team');
    await disconnectOAuth('xai-oauth', 'team');
    await deleteUserApiKey('openai', 'team');
    expect(h.put).toHaveBeenCalledWith('/api/v1/dalton/team-credentials/api-keys', {
      api_keys: { openai: 'sk-team' },
    });
    expect(h.delete.mock.calls.map((c) => c[0])).toEqual([
      '/api/v1/dalton/team-credentials/oauth/xai',
      '/api/v1/dalton/team-credentials/api-keys/openai',
    ]);
  });

  it('separates React Query cache keys between general reads and team settings', () => {
    expect(apiKeysQueryKey()).toEqual(['user', 'api-keys']);
    expect(apiKeysQueryKey('team')).toEqual(['user', 'api-keys', 'team']);
    expect(oauthStatusQueryKey('codex')).toEqual(['oauth', 'codex']);
    expect(oauthStatusQueryKey('codex', 'team')).toEqual(['oauth', 'codex', 'team']);
  });

  it('member model picker reads merged team subscription availability via general routes without hitting admin team endpoints', async () => {
    h.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/users/me/api-keys') {
        return {
          data: {
            byok_enabled: true,
            providers: [
              { provider: 'openai', display_name: 'OpenAI', access_type: 'api_key', has_key: true, masked_key: null, base_url: null, is_custom: false, source: 'team' },
              { provider: 'my-personal-gw', display_name: 'my-personal-gw', parent_provider: 'openai', has_key: true, masked_key: 'sk-...9999', base_url: 'https://personal.example/v1', is_custom: true },
            ],
          },
        };
      }
      if (url === '/api/v1/oauth/codex/status') {
        return {
          data: {
            connected: true,
            state: 'connected',
            email: null,
            account_id: null,
            plan_type: null,
            expires_at: null,
            source: 'team',
          },
        };
      }
      return { data: { connected: false, state: 'disconnected' } };
    });

    const { result } = renderHook(() => useConfiguredProviders(), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => {
      expect(result.current.configuredSet.has('codex-oauth')).toBe(true);
      expect(result.current.configuredSet.has('openai')).toBe(true);
      expect(result.current.configuredSet.has('my-personal-gw')).toBe(true);
    });

    // Zero calls to admin-only team-credentials endpoints
    const urls = h.get.mock.calls.map((c) => c[0]);
    expect(urls.some((u) => u.startsWith('/api/v1/dalton/team-credentials/'))).toBe(false);
    expect(urls).toContain('/api/v1/users/me/api-keys');
    expect(urls).toContain('/api/v1/oauth/codex/status');

    const codex = result.current.providers.find((p) => p.provider === 'codex-oauth');
    const openai = result.current.providers.find((p) => p.provider === 'openai');
    const personalGw = result.current.providers.find((p) => p.provider === 'my-personal-gw');
    expect(isTeamSourcedProvider(codex)).toBe(true);
    expect(isTeamSourcedProvider(openai)).toBe(true);
    expect(isTeamSourcedProvider(personalGw)).toBe(false);
    expect(canDisconnectConfiguredProvider(codex, undefined)).toBe(false);
    expect(canDisconnectConfiguredProvider(codex, 'team')).toBe(true);
    expect(canDisconnectConfiguredProvider(personalGw, undefined)).toBe(true);
  });

  it('useRemoveAccess refuses team-sourced subscription outside team scope without DELETE or preference pruning', async () => {
    const { result } = renderHook(() => useRemoveAccess(), {
      wrapper: makeWrapper(),
    });

    await result.current({
      provider: 'codex-oauth',
      display_name: 'ChatGPT',
      access_type: 'oauth',
      state: 'connected',
      source: 'team',
    });

    expect(h.delete).not.toHaveBeenCalled();
    expect(h.put).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
  });

  it('routes useConfiguredProviders inside CredentialScopeProvider(team) to admin team endpoints', async () => {
    h.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/dalton/team-credentials/api-keys') {
        return { data: { byok_enabled: true, providers: [] } };
      }
      return { data: { connected: false, state: 'disconnected' } };
    });

    const { result } = renderHook(() => useConfiguredProviders(), {
      wrapper: makeWrapper('team'),
    });

    await waitFor(() => {
      expect(result.current.isLoading).toBe(false);
    });

    const urls = h.get.mock.calls.map((c) => c[0]);
    expect(urls).toContain('/api/v1/dalton/team-credentials/api-keys');
    expect(urls).toContain('/api/v1/dalton/team-credentials/oauth/codex/status');
    expect(urls).not.toContain('/api/v1/users/me/api-keys');
    expect(urls).not.toContain('/api/v1/oauth/codex/status');
  });

  it('keeps single-user OSS mode on upstream personal routes even when scope=team is passed', async () => {
    h.isDaltonAuth = false;
    await getOAuthStatus('codex-oauth', 'team');
    await updateUserApiKeys({ api_keys: { openai: 'sk-oss' } }, 'team');
    await testApiKey('openai', 'sk-oss', undefined, undefined, undefined, 'team');

    expect(h.get).toHaveBeenCalledWith('/api/v1/oauth/codex/status');
    expect(h.put).toHaveBeenCalledWith('/api/v1/users/me/api-keys', { api_keys: { openai: 'sk-oss' } });
    expect(h.post).toHaveBeenCalledWith('/api/v1/keys/test', {
      provider: 'openai',
      api_key: 'sk-oss',
      base_url: undefined,
    });
  });
});
