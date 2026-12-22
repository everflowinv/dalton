// DALTON-HOOK(standalone-core): Vitest coverage for CustomProviderConnect surfacing Core format hint on save
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { daltonAuthMock } from '@/test/mocks/daltonAuth'; // DALTON-HOOK(test-isolation)
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';
import { queryKeys } from '@/lib/queryKeys';
import { CredentialScopeProvider } from '@/lib/dalton/credentialRoutes';
import { CustomProviderConnect } from '../steps/connectStep/CustomProviderConnect';

const h = vi.hoisted(() => ({
  isDaltonAuth: false,
  teamCreds: { isShared: false, canManage: true },
  connected: vi.fn(),
  testApiKey: vi.fn(),
  updatePreferences: vi.fn(async (_payload: unknown) => ({})),
  updateApiKeys: vi.fn(async (_payload: unknown) => ({})),
  useUpdateApiKeysScope: vi.fn(),
  refresh: vi.fn(async () => ({})),
}));

vi.mock('@/config/brand', () => ({
  BRAND_NAME: 'LangAlpha',
  BRAND_MARK: 'langalpha',
  isDaltonBuild: true,
  isCoreProfileBuild: false,
  faviconHref: () => '/logo-favicon.svg',
}));

vi.mock('@/config/daltonAuth', () => daltonAuthMock({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
})); // DALTON-HOOK(test-isolation)

// DALTON-HOOK(team-credentials): export shared fetchTeamCredentialsStatus alongside useTeamCredentials mock
vi.mock('@/hooks/useTeamCredentials', () => ({
  fetchTeamCredentialsStatus: vi.fn(async () => ({
    sharing: 'off',
    enabled: false,
    holder_user_id: null,
    credential_user_id: 'local-user',
    is_pm: true,
    can_disconnect: true,
    can_invite: false,
    caller_tier: 'admin',
    colleague_sharing_enabled: false,
    auth_mode: 'oss',
  })),
  useTeamCredentials: () => h.teamCreds,
}));

vi.mock('@/api/model', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/model')>();
  return {
    ...actual,
    testApiKey: h.testApiKey,
  };
});

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({ preferences: { model_preference: {} } }),
}));

vi.mock('@/hooks/useStoredPreferences', () => ({
  useReadStoredPreferences: () => async () => ({ model_preference: {} }),
}));

vi.mock('@/hooks/useUpdatePreferences', () => ({
  useUpdatePreferences: () => ({ mutateAsync: h.updatePreferences }),
}));

vi.mock('@/hooks/useApiKeys', () => ({
  useUpdateApiKeys: (scope?: string) => {
    h.useUpdateApiKeysScope(scope);
    return { mutateAsync: h.updateApiKeys };
  },
}));

vi.mock('@/hooks/useModelAccessActions', () => ({
  useRefreshAfterAccessChange: () => h.refresh,
}));

vi.mock('@/hooks/useProviderCatalog', () => ({
  useProviderCatalog: () => ({ connectionOf: (p: string) => p }),
}));

vi.mock('@/hooks/useProviderModels', () => ({
  useEndpointModels: () => ({
    data: { status: 'ok', recognized: [{ name: 'resp-only-1', model_id: 'resp-only-1', display_name: 'Resp Only 1' }], others: [] },
    settled: true,
    isFetching: false,
    isError: false,
    error: null,
  }),
}));

vi.mock('@/components/modelAccess/endpointTrust', () => ({
  useEndpointVerdict: () => true,
}));

vi.mock('../steps/connectStep/shared', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../steps/connectStep/shared')>();
  return {
    ...actual,
    useProviderConnected: () => h.connected,
  };
});

describe('CustomProviderConnect Core format hint display', () => {
  beforeEach(() => {
    h.isDaltonAuth = false;
    h.teamCreds = { isShared: false, canManage: true };
    h.connected.mockReset();
    h.testApiKey.mockReset();
    h.updatePreferences.mockClear();
    h.updateApiKeys.mockClear();
    h.useUpdateApiKeysScope.mockClear();
    h.refresh.mockClear();
  });

  it('displays tool_calling_hint returned on Core custom provider save and does not advance past the warning', async () => {
    const hint = '网关只支持 Responses 接口，请在提供商设置里打开 Responses 格式';
    h.testApiKey.mockResolvedValue({
      success: true,
      model: 'resp-only-1',
      tool_calling: null,
      tool_calling_models: { 'resp-only-1': null },
      tool_calling_hint: hint,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.models.all, {
      dalton_profile: 'core',
      models: {},
      model_metadata: {},
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <CustomProviderConnect state={{ method: 'api_key', answering: true }} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.change(screen.getByLabelText(/Provider name|提供商名称/i), { target: { value: 'Resp GW' } });
    fireEvent.change(screen.getByLabelText(/Base URL/i), { target: { value: 'https://resp.acme.test/v1' } });
    fireEvent.change(screen.getByPlaceholderText(/Paste your API key here/i), { target: { value: 'sk-resp-1234' } });

    const continueBtn = screen.getByRole('button', { name: /continue|继续/i });
    fireEvent.click(continueBtn);

    const hintEl = await screen.findByTestId('api-key-test-hint');
    expect(hintEl).toHaveTextContent(hint);
    await waitFor(() => expect(h.testApiKey).toHaveBeenCalledTimes(1));
    expect(h.connected).not.toHaveBeenCalled();
  });

  it('displays rate-limit hint and stays on form when /api/v1/keys/test returns HTTP 429 on retry', async () => {
    h.testApiKey.mockRejectedValue({ response: { status: 429, data: { detail: 'Too many test requests.' } } });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.models.all, {
      dalton_profile: 'core',
      models: {},
      model_metadata: {},
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <CustomProviderConnect state={{ method: 'api_key', answering: true }} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.change(screen.getByLabelText(/Provider name|提供商名称/i), { target: { value: 'Resp GW' } });
    fireEvent.change(screen.getByLabelText(/Base URL/i), { target: { value: 'https://resp.acme.test/v1' } });
    fireEvent.change(screen.getByPlaceholderText(/Paste your API key here/i), { target: { value: 'sk-resp-1234' } });

    fireEvent.click(screen.getByRole('button', { name: /continue|继续/i }));

    const hintEl = await screen.findByTestId('api-key-test-hint');
    expect(hintEl).toHaveTextContent('检查过于频繁，请稍后重试');
    await waitFor(() => expect(h.testApiKey).toHaveBeenCalledTimes(1));
    expect(h.connected).not.toHaveBeenCalled();
  });
});

describe('CustomProviderConnect personal vs team scope access', () => {
  beforeEach(() => {
    h.isDaltonAuth = true;
    h.teamCreds = { isShared: true, canManage: false };
    h.connected.mockReset();
    h.testApiKey.mockReset();
    h.testApiKey.mockResolvedValue({ success: true });
    h.updatePreferences.mockClear();
    h.updateApiKeys.mockClear();
    h.useUpdateApiKeysScope.mockClear();
    h.refresh.mockClear();
  });

  it('lets a non-admin member entering from personal scope see the form, personal description, and save via the personal route', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <CustomProviderConnect state={{ method: 'api_key', isCustom: true, credentialScope: 'personal' }} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByRole('heading', { name: 'Add personal custom endpoint' })).toBeInTheDocument();
    expect(
      screen.getByText('Visible and usable only by you with your personal API key.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/managed by the administrator/i)).toBeNull();

    fireEvent.change(screen.getByLabelText(/Provider name|提供商名称/i), { target: { value: 'My Gateway' } });
    fireEvent.change(screen.getByLabelText(/Base URL/i), { target: { value: 'https://gw.example.com/v1' } });
    fireEvent.change(screen.getByPlaceholderText(/Paste your API key here/i), { target: { value: 'sk-personal-9999' } });
    fireEvent.click(screen.getByRole('button', { name: /continue|继续/i }));

    await waitFor(() => expect(h.updateApiKeys).toHaveBeenCalledTimes(1));
    expect(h.useUpdateApiKeysScope).toHaveBeenCalledWith('personal');
    expect(h.updateApiKeys).toHaveBeenCalledWith({
      api_keys: { 'my-gateway': 'sk-personal-9999' },
      base_urls: { 'my-gateway': 'https://gw.example.com/v1' },
      byok_enabled: true,
    });
    expect(h.updatePreferences).toHaveBeenCalledWith(
      expect.objectContaining({
        model_preference: expect.objectContaining({
          custom_providers: [
            expect.objectContaining({
              name: 'my-gateway',
            }),
          ],
          custom_models: [
            expect.objectContaining({
              provider: 'my-gateway',
            }),
          ],
        }),
      }),
    );
    expect(h.connected).toHaveBeenCalledWith(
      expect.objectContaining({
        provider: 'my-gateway',
        displayName: 'My Gateway',
        justConnected: true,
        credentialScope: 'personal',
      }),
    );
  });

  it('returns to Settings personal model access on Back when opened from personal access, and preserves scope when opened from wizard', () => {
    function Probe() {
      const loc = useLocation();
      return (
        <div data-testid="route-probe">
          {`${loc.pathname}${loc.search}${loc.hash}|${JSON.stringify(loc.state ?? null)}`}
        </div>
      );
    }

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const first = render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/setup/connect']}>
          <Routes>
            <Route
              path="/setup/connect"
              element={<CustomProviderConnect state={{ method: 'api_key', isCustom: true, credentialScope: 'personal' }} />}
            />
            <Route path="/settings" element={<Probe />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: /back/i }));
    expect(screen.getByTestId('route-probe')).toHaveTextContent('/settings?tab=model#model-access|null');
    first.unmount();

    // Opened from wizard ProviderStep (list set): Back returns to /setup/provider carrying credentialScope
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/setup/connect']}>
          <Routes>
            <Route
              path="/setup/connect"
              element={<CustomProviderConnect state={{ method: 'api_key', list: 'api_key', isCustom: true, credentialScope: 'personal' }} />}
            />
            <Route path="/setup/provider" element={<Probe />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: /back/i }));
    expect(screen.getByTestId('route-probe')).toHaveTextContent('/setup/provider|{"list":"api_key","credentialScope":"personal"}');
  });

  it('keeps the admin-managed notice for a non-admin member in team scope', () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <CredentialScopeProvider scope="team">
          <MemoryRouter>
            <CustomProviderConnect state={{ method: 'api_key', isCustom: true }} />
          </MemoryRouter>
        </CredentialScopeProvider>
      </QueryClientProvider>,
    );

    expect(screen.getByText(/managed by the administrator|由管理员管理/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Provider name|提供商名称/i)).toBeNull();
    expect(screen.queryByRole('button', { name: /continue|继续/i })).toBeNull();
  });

  it('keeps upstream title, description, and form in single-user mode', () => {
    h.isDaltonAuth = false;
    h.teamCreds = { isShared: false, canManage: true };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <CustomProviderConnect state={{ method: 'api_key', isCustom: true }} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByRole('heading', { name: 'Add custom provider' })).toBeInTheDocument();
    expect(
      screen.getByText(/Any endpoint that speaks the OpenAI Responses or Chat Completions API/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Visible and usable only by you with your personal API key.'),
    ).toBeNull();
    expect(screen.getByLabelText(/Provider name|提供商名称/i)).toBeInTheDocument();
  });
});
