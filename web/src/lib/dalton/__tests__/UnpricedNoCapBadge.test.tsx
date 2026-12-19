import { afterEach, describe, expect, it, vi } from 'vitest';
import { daltonAuthMock } from '@/test/mocks/daltonAuth';
import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { apiKeysQueryKey, CredentialScopeProvider, type CredentialScope } from '@/lib/dalton/credentialRoutes';

const h = vi.hoisted(() => ({
  daltonAuth: true,
  entryFor: (provider: string) => ({ provider }) as Record<string, unknown> | null,
  preferences: null as Record<string, unknown> | null,
  manifest: {} as Record<string, { provider: string; model_id?: string; pricing?: { input: number; output: number } }>,
  rawModels: {} as Record<string, { models: string[] }>,
  connected: [] as string[],
  available: undefined as Record<string, unknown> | undefined,
}));

vi.mock('@/config/daltonAuth', () => daltonAuthMock({
  get isDaltonAuth() {
    return h.daltonAuth;
  },
}));
vi.mock('@/hooks/useAllModels', () => ({
  useAllModels: () => ({ rawModels: h.rawModels, metadata: h.manifest, isLoading: false }),
}));
vi.mock('@/hooks/useModels', () => ({ useModels: () => ({ models: { model_metadata: h.manifest } }) }));
vi.mock('@/hooks/usePreferences', () => ({ usePreferences: () => ({ preferences: h.preferences, isLoaded: true }) }));
vi.mock('@/hooks/useStoredPreferences', () => ({ useReadStoredPreferences: () => async () => h.preferences }));
vi.mock('@/hooks/useUpdatePreferences', () => ({ useUpdatePreferences: () => ({ mutateAsync: vi.fn(async () => ({})) }) }));
vi.mock('@/hooks/useConfiguredProviders', () => ({
  useConfiguredProviders: () => ({ configuredSet: new Set(h.connected), providers: [] }),
}));
vi.mock('@/hooks/useProviderCatalog', () => ({
  useProviderCatalog: () => ({
    entryFor: (provider: string) => h.entryFor(provider),
    connectionOf: (provider: string) => provider,
  }),
}));
vi.mock('@/hooks/useProviderModels', () => ({
  useAvailableModels: () => ({ data: h.available, isLoading: false, isFetching: false }),
  useLocalProviderModels: () => ({ data: undefined, isLoading: false, isError: false }),
  useRefreshAvailableModels: () => vi.fn(),
}));

import { useModelPicker } from '@/components/modelAccess/useModelPicker';
import { ModelPickerList } from '@/components/modelAccess/ModelPicker';

function Harness({ provider }: { provider: string }) {
  const picker = useModelPicker({ provider });
  return <ModelPickerList picker={picker} />;
}

function renderPicker({
  provider,
  apiKeyRows,
  scope,
}: {
  provider: string;
  apiKeyRows?: Array<Record<string, unknown>>;
  scope?: CredentialScope;
}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (apiKeyRows !== undefined) {
    qc.setQueryData(apiKeysQueryKey(), { byok_enabled: true, providers: apiKeyRows });
  }
  const inner = <Harness provider={provider} />;
  return render(
    <QueryClientProvider client={qc}>
      {scope ? <CredentialScopeProvider scope={scope}>{inner}</CredentialScopeProvider> : inner}
    </QueryClientProvider>,
  );
}

afterEach(() => {
  h.daltonAuth = true;
  h.entryFor = (provider: string) => ({ provider });
  h.preferences = null;
  h.manifest = {};
  h.rawModels = {};
  h.connected = [];
  h.available = undefined;
});

describe('ModelPickerList UnpricedNoCapBadge', () => {
  it('renders TagBadge unpricedNoCap only on unpriced rows of a built-in provider using a personal API key', async () => {
    h.connected = ['go'];
    h.preferences = {
      model_preference: {
        custom_models: [{ name: 'my-unpriced', model_id: 'my-unpriced', provider: 'go' }],
      },
      other_preference: { starred_models: ['my-unpriced'] },
    };
    h.available = {
      provider: 'go',
      status: 'ok',
      ready: [],
      missing: [],
      others: [
        { id: 'priced-model', display_name: 'Priced Model', described: true, route: 'go', pricing: { input: 1, output: 2 } },
        { id: 'free-model', display_name: 'Free Model', described: true, route: 'go' },
      ],
    };

    renderPicker({
      provider: 'go',
      apiKeyRows: [{ provider: 'go', access_type: 'api_key', has_key: true, masked_key: 'sk-...1111' }],
    });

    await waitFor(() => expect(screen.getByText('Priced Model')).toBeInTheDocument());
    expect(screen.getByText('Free Model')).toBeInTheDocument();
    expect(screen.getByText('my-unpriced')).toBeInTheDocument();
    const badges = screen.getAllByText('Unpriced · excluded from cap');
    expect(badges).toHaveLength(2);
    // Uses upstream TagBadge styling (text-[0.625rem]) rather than ModelPicker's local Tag
    expect(badges[0].className).toContain('text-[0.625rem]');
  });

  it('never renders unpricedNoCap on personal custom endpoints (entry=null or is_custom=true)', async () => {
    h.entryFor = () => null;
    h.connected = ['my-gateway'];
    h.preferences = {
      model_preference: {
        custom_providers: [{ name: 'my-gateway', parent_provider: 'openai' }],
        custom_models: [{ name: 'alias-model', model_id: 'gpt-alias', provider: 'my-gateway' }],
      },
      other_preference: { starred_models: ['alias-model'] },
    };

    renderPicker({
      provider: 'my-gateway',
      scope: 'personal',
      apiKeyRows: [{ provider: 'my-gateway', access_type: 'api_key', is_custom: true, has_key: true, masked_key: 'sk-...9999' }],
    });

    await waitFor(() => expect(screen.getByText('alias-model')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
  });

  it('omits unpricedNoCap when API-keys cache is missing, even inside personal scope', async () => {
    h.connected = ['go'];
    h.available = {
      provider: 'go',
      status: 'ok',
      ready: [],
      missing: [],
      others: [{ id: 'free-model', display_name: 'Free Model', described: true, route: 'go' }],
    };

    renderPicker({ provider: 'go', scope: 'personal' });

    await waitFor(() => expect(screen.getByText('Free Model')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
  });

  it('omits unpricedNoCap for team keys, coding plans, OAuth subscriptions, and single-user mode', async () => {
    h.connected = ['go'];
    h.available = {
      provider: 'go',
      status: 'ok',
      ready: [],
      missing: [],
      others: [{ id: 'free-model', display_name: 'Free Model', described: true, route: 'go' }],
    };

    // Team-sourced API key
    const teamRender = renderPicker({
      provider: 'go',
      apiKeyRows: [{ provider: 'go', access_type: 'api_key', has_key: true, source: 'team' }],
    });
    await waitFor(() => expect(screen.getByText('Free Model')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
    teamRender.unmount();

    // Coding plan
    h.entryFor = (provider: string) => ({ provider, access_type: 'coding_plan' });
    const planRender = renderPicker({
      provider: 'go',
      apiKeyRows: [{ provider: 'go', access_type: 'coding_plan', has_key: true, masked_key: 'sk-...2222' }],
    });
    await waitFor(() => expect(screen.getByText('Free Model')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
    planRender.unmount();

    // OAuth subscription
    h.entryFor = (provider: string) => ({ provider, access_type: 'oauth' });
    h.connected = ['codex-oauth'];
    h.manifest = { 'gpt-sub': { provider: 'codex-oauth' } };
    h.rawModels = { 'codex-oauth': { models: ['gpt-sub'] } };
    h.available = undefined;
    const oauthRender = renderPicker({
      provider: 'codex-oauth',
      scope: 'personal',
      apiKeyRows: [{ provider: 'codex-oauth', access_type: 'oauth', has_key: true }],
    });
    await waitFor(() => expect(screen.getByText('gpt-sub')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
    oauthRender.unmount();

    // Single-user mode
    h.daltonAuth = false;
    h.entryFor = (provider: string) => ({ provider, access_type: 'api_key' });
    h.connected = ['go'];
    h.manifest = {};
    h.rawModels = {};
    h.available = {
      provider: 'go',
      status: 'ok',
      ready: [],
      missing: [],
      others: [{ id: 'free-model', display_name: 'Free Model', described: true, route: 'go' }],
    };
    renderPicker({
      provider: 'go',
      apiKeyRows: [{ provider: 'go', access_type: 'api_key', has_key: true, masked_key: 'sk-...1111' }],
    });
    await waitFor(() => expect(screen.getByText('Free Model')).toBeInTheDocument());
    expect(screen.queryByText('Unpriced · excluded from cap')).toBeNull();
  });
});
