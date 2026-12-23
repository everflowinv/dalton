import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import i18n from '@/i18n';
import type {
  ResearchSourceAccessItem,
  ResearchSourceAccessResponse,
  fetchResearchSourceAccess,
  updateResearchSourceAccess,
} from '@/lib/dalton/deploymentCredentials';
import type {
  TeamConnectorItem,
  TeamConnectorsResponse,
  createTeamConnector,
  deleteTeamConnector,
  fetchTeamConnectors,
  updateTeamConnector,
} from '@/lib/dalton/teamConnectors';

const mocks = vi.hoisted(() => ({
  tier: 'admin' as 'admin' | 'internal' | 'external' | null,
  status: 'ready' as 'ready' | 'loading',
  isMultiUserAuth: true,
  fetchMock: vi.fn<typeof fetchResearchSourceAccess>(),
  updateMock: vi.fn<typeof updateResearchSourceAccess>(),
  fetchTeamMock: vi.fn<typeof fetchTeamConnectors>(),
  createTeamMock: vi.fn<typeof createTeamConnector>(),
  updateTeamMock: vi.fn<typeof updateTeamConnector>(),
  deleteTeamMock: vi.fn<typeof deleteTeamConnector>(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    tier: mocks.tier,
    status: mocks.status,
    authMode: mocks.isMultiUserAuth ? ('local' as const) : ('oss' as const),
    isPlatform: false,
    isKnown: mocks.tier !== null,
    isConfirming: false,
    isMultiUserAuth: mocks.isMultiUserAuth,
    isSingleUserOss: !mocks.isMultiUserAuth,
    isAdmin: mocks.tier === 'admin',
    isInternal: mocks.tier === 'admin' || mocks.tier === 'internal',
    isExternal: mocks.tier === 'external',
  }),
}));

vi.mock('@/lib/dalton/deploymentCredentials', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/deploymentCredentials')>();
  return {
    ...actual,
    fetchResearchSourceAccess: (...args: Parameters<typeof actual.fetchResearchSourceAccess>) =>
      mocks.fetchMock(...args),
    updateResearchSourceAccess: (...args: Parameters<typeof actual.updateResearchSourceAccess>) =>
      mocks.updateMock(...args),
  };
});

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: async (url: string) => {
        if (url === '/api/v1/dalton/deployment-settings/team-connectors') {
          return { data: await mocks.fetchTeamMock(), status: 200, statusText: 'OK', headers: {} };
        }
        return actual.api.get(url);
      },
      post: async (url: string, body?: unknown) => {
        if (url === '/api/v1/dalton/deployment-settings/team-connectors') {
          return {
            data: await mocks.createTeamMock(body as Parameters<typeof createTeamConnector>[0]),
            status: 200,
            statusText: 'OK',
            headers: {},
          };
        }
        return actual.api.post(url, body);
      },
      patch: async (url: string, body?: unknown) => {
        const prefix = '/api/v1/dalton/deployment-settings/team-connectors/';
        if (url.startsWith(prefix)) {
          const id = decodeURIComponent(url.slice(prefix.length));
          return {
            data: await mocks.updateTeamMock(id, body as Parameters<typeof updateTeamConnector>[1]),
            status: 200,
            statusText: 'OK',
            headers: {},
          };
        }
        return actual.api.patch(url, body);
      },
      delete: async (url: string, config?: { data?: unknown }) => {
        const prefix = '/api/v1/dalton/deployment-settings/team-connectors/';
        if (url.startsWith(prefix)) {
          const id = decodeURIComponent(url.slice(prefix.length));
          return {
            data: await mocks.deleteTeamMock(
              id,
              config?.data as Parameters<typeof deleteTeamConnector>[1],
            ),
            status: 200,
            statusText: 'OK',
            headers: {},
          };
        }
        return actual.api.delete(url, config);
      },
    },
  };
});

import { DaltonDataSourceAccessPanel } from '../DaltonDataSourceAccessPanel';

const SAMPLE_SOURCES: ResearchSourceAccessItem[] = [
  {
    source_id: 'company-wiki',
    server_name: 'dalton_company_wiki',
    label_zh: '公司资料库',
    label_en: 'Company Wiki',
    description_zh: '团队沉淀的公司与行业研究笔记。',
    description_en: 'Team-curated company and sector research notes.',
    default_external_readable: false,
    external_readable: false,
    overridden: false,
    enabled: true,
    is_extra_plugin: false,
    prefixes: ['wiki'],
  },
  {
    source_id: 'alphaengine',
    server_name: 'dalton_alphaengine',
    label_zh: '卖方研报与业绩会（AlphaEngine）',
    label_en: 'Sell-Side Research (AlphaEngine)',
    description_zh: '卖方研究报告与业绩会转写。',
    description_en: 'Sell-side reports and earnings transcripts.',
    default_external_readable: true,
    external_readable: true,
    overridden: false,
    enabled: true,
    is_extra_plugin: false,
    prefixes: [],
  },
  {
    source_id: 'acme-notes',
    server_name: 'dalton_acme_notes',
    label_zh: 'Acme 内部纪要',
    label_en: 'acme-notes',
    description_zh: '第三方插件研究数据源',
    description_en: 'Third-party Acme notes connector.',
    default_external_readable: false,
    external_readable: false,
    overridden: false,
    enabled: true,
    is_extra_plugin: true,
    prefixes: ['acme'],
  },
];

const SAMPLE_CONNECTORS: TeamConnectorItem[] = [
  {
    id: 'tc-0123456789abcdef01234567',
    name: 'internal_docs',
    url: 'https://docs.example.com/mcp',
    auth: 'shared',
    enabled: true,
    external_readable: false,
    description: '内部文档检索服务',
    has_credential: true,
    connector_revision: 1,
  },
  {
    id: 'tc-fedcba9876543210fedcba98',
    name: 'linear_team',
    url: 'https://linear.example.com/mcp',
    auth: 'member',
    enabled: true,
    external_readable: true,
    description: '团队项目管理',
    has_credential: false,
    connector_revision: 2,
  },
];

function makeApiError(status: number, data: unknown): ApiError {
  return new ApiError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', {
    status,
    statusText: String(status),
    headers: {},
    data,
  });
}

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={qc}>
      <DaltonDataSourceAccessPanel />
    </QueryClientProvider>,
  );
  return { ...utils, queryClient: qc };
}

describe('DaltonDataSourceAccessPanel', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: ['mcp_client'],
      connectors: [],
    });
  });

  afterEach(async () => {
    vi.clearAllMocks();
    mocks.tier = 'admin';
    mocks.status = 'ready';
    mocks.isMultiUserAuth = true;
    await i18n.changeLanguage('zh-CN');
  });

  it('lists all loaded research sources including third-party plugin with default off and toggles override', async () => {
    await i18n.changeLanguage('zh-CN');
    const initial: ResearchSourceAccessResponse = {
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    };
    mocks.fetchMock.mockResolvedValue(initial);
    const updatedSources = SAMPLE_SOURCES.map((s) =>
      s.source_id === 'acme-notes' ? { ...s, external_readable: true, overridden: true } : s,
    );
    mocks.updateMock.mockResolvedValue({
      revision: 6,
      changed: ['acme-notes'],
      sources: updatedSources,
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('data-source-row-company-wiki')).toBeInTheDocument();
    });
    expect(screen.getByTestId('data-source-row-alphaengine')).toBeInTheDocument();
    expect(screen.getByTestId('data-source-row-acme-notes')).toBeInTheDocument();
    expect(screen.getByTestId('data-source-plugin-badge-acme-notes')).toBeInTheDocument();

    const acmeToggle = screen.getByTestId('data-source-toggle-acme-notes');
    expect(acmeToggle).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByTestId('data-source-toggle-alphaengine')).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(acmeToggle);

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 5,
        overrides: { 'acme-notes': true },
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('data-source-toggle-acme-notes')).toHaveAttribute('aria-checked', 'true');
      expect(screen.getByTestId('data-source-reset-acme-notes')).toBeInTheDocument();
      expect(screen.getByTestId('data-source-access-feedback')).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(mocks.fetchTeamMock).toHaveBeenCalledTimes(2);
    });
  });

  it('blocks non-admin members from fetching or modifying data source access settings', async () => {
    for (const tier of ['internal', 'external'] as const) {
      mocks.tier = tier;
      const { unmount } = renderPanel();
      expect(screen.getByTestId('data-source-access-admin-only')).toBeInTheDocument();
      expect(mocks.fetchMock).not.toHaveBeenCalled();
      expect(mocks.updateMock).not.toHaveBeenCalled();
      expect(mocks.fetchTeamMock).not.toHaveBeenCalled();
      unmount();
    }
  });

  it('hides team connectors card and skips request in single-user mode', async () => {
    mocks.isMultiUserAuth = false;
    mocks.fetchMock.mockResolvedValue({
      revision: 3,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('data-source-row-company-wiki')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('team-connectors-card')).not.toBeInTheDocument();
    expect(mocks.fetchTeamMock).not.toHaveBeenCalled();
  });

  it('shows empty state with add button when no team connectors exist', async () => {
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: [],
      connectors: [],
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('team-connectors-empty')).toBeInTheDocument();
    });
    expect(screen.getByTestId('team-connectors-empty-add-button')).toBeInTheDocument();
  });

  it('renders team connectors, toggles enabled & external switches, refreshes both queries, and confirms delete', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    const member = SAMPLE_CONNECTORS[1];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: ['mcp_client'],
      connectors: SAMPLE_CONNECTORS,
    });
    mocks.updateTeamMock.mockResolvedValue({
      revision: 6,
      connector: { ...shared, enabled: false },
    });
    mocks.updateMock.mockResolvedValue({
      revision: 6,
      changed: [shared.id],
      sources: SAMPLE_SOURCES,
    });
    mocks.deleteTeamMock.mockResolvedValue({
      revision: 7,
      deleted_id: member.id,
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-row-${shared.id}`)).toBeInTheDocument();
    });
    expect(screen.getByTestId(`team-connector-auth-badge-${shared.id}`)).toHaveTextContent('团队共用凭据');
    expect(screen.getByTestId(`team-connector-auth-badge-${member.id}`)).toHaveTextContent('成员各自登录');

    // Toggle enabled switch on shared connector
    fireEvent.click(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`));
    await waitFor(() => {
      expect(mocks.updateTeamMock).toHaveBeenCalledWith(shared.id, {
        expected_revision: 5,
        enabled: false,
      });
    });
    // Both queries invalidated/refetched
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
      expect(mocks.fetchTeamMock).toHaveBeenCalledTimes(2);
    });

    // Toggle external readable switch reusing updateResearchSourceAccess
    fireEvent.click(screen.getByTestId(`team-connector-external-toggle-${shared.id}`));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 5,
        overrides: { [shared.id]: true },
      });
    });

    // Delete opens ConfirmDialog mentioning disconnecting member sign-ins
    fireEvent.click(screen.getByTestId(`team-connector-delete-${member.id}`));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/成员登录将被断开/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: '确认删除' }));

    await waitFor(() => {
      expect(mocks.deleteTeamMock).toHaveBeenCalledWith(member.id, {
        expected_revision: 5,
      });
    });
  });

  it('requires re-entering credentials after changing URL or switching auth mode in edit modal', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    const member = SAMPLE_CONNECTORS[1];
    mocks.fetchMock.mockResolvedValue({
      revision: 8,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 8,
      reserved_names: [],
      connectors: SAMPLE_CONNECTORS,
    });
    mocks.updateTeamMock.mockResolvedValue({
      revision: 9,
      connector: { ...shared, url: 'https://new-docs.example.com/mcp', connector_revision: 2 },
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-edit-${shared.id}`)).toBeInTheDocument();
    });

    // Edit shared connector
    fireEvent.click(screen.getByTestId(`team-connector-edit-${shared.id}`));
    const modal = await screen.findByRole('dialog');
    expect(within(modal).getByTestId('team-connector-token-input')).toHaveValue('');
    expect(within(modal).getByText(/留空则保持原有凭据不变。/)).toBeInTheDocument();
    expect(within(modal).getByText(/填写新凭据会替换原来的全部请求头。/)).toBeInTheDocument();
    expect(within(modal).queryByText('common.cancel')).not.toBeInTheDocument();
    expect(within(modal).queryByText('外部成员可用')).not.toBeInTheDocument();
    // Advanced headers fold is closed by default
    expect(within(modal).queryByTestId('team-connector-add-header')).not.toBeInTheDocument();
    fireEvent.click(within(modal).getByTestId('team-connector-advanced-headers-toggle'));
    expect(await within(modal).findByTestId('team-connector-add-header')).toBeInTheDocument();

    // Change URL -> hint changes and submit requires credentials
    fireEvent.change(within(modal).getByTestId('team-connector-url-input'), {
      target: { value: 'https://new-docs.example.com/mcp' },
    });
    expect(within(modal).queryByText(/留空则保持原有凭据不变。/)).not.toBeInTheDocument();
    expect(within(modal).getByText(/地址已更改，需要重新填写凭据。/)).toBeInTheDocument();

    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));
    expect(await within(modal).findByTestId('team-connector-error-headers')).toBeInTheDocument();
    expect(mocks.updateTeamMock).not.toHaveBeenCalled();

    // Fill token and save
    fireEvent.change(within(modal).getByTestId('team-connector-token-input'), {
      target: { value: 'new-secret-token' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));
    await waitFor(() => {
      expect(mocks.updateTeamMock).toHaveBeenCalledWith(shared.id, {
        expected_revision: 8,
        name: shared.name,
        url: 'https://new-docs.example.com/mcp',
        auth: 'shared',
        description: shared.description,
        headers: { Authorization: 'Bearer new-secret-token' },
      });
    });

    // Edit member connector and switch to shared -> must fill credentials
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-edit-${member.id}`));
    const memberModal = await screen.findByRole('dialog');
    fireEvent.click(within(memberModal).getByTestId('team-connector-auth-shared'));
    expect(within(memberModal).getByText('切换为团队共用凭据后，需要填写凭据。')).toBeInTheDocument();
    fireEvent.click(within(memberModal).getByTestId('team-connector-modal-submit'));
    expect(await within(memberModal).findByTestId('team-connector-error-headers')).toBeInTheDocument();
  });

  it('shows 409 conflict notice and refetches both queries', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    const teamResp: TeamConnectorsResponse = {
      revision: 5,
      reserved_names: [],
      connectors: [shared],
    };
    mocks.fetchTeamMock.mockResolvedValue(teamResp);
    mocks.updateTeamMock.mockRejectedValue(
      makeApiError(409, { code: 'revision_conflict', current_revision: 6 }),
    );

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`));

    await waitFor(() => {
      expect(screen.getByTestId('team-connectors-feedback')).toHaveTextContent('刚被别人改过，请刷新');
    });
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
      expect(mocks.fetchTeamMock).toHaveBeenCalledTimes(2);
    });
  });

  it('maps 422 validation errors under corresponding modal inputs', async () => {
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: [],
      connectors: [],
    });
    mocks.createTeamMock.mockRejectedValue(
      makeApiError(422, {
        code: 'validation_error',
        errors: [
          { setting_name: 'name', reason: 'duplicate_name' },
          { setting_name: 'url', reason: 'blocked_url' },
          { setting_name: 'headers', reason: 'invalid_headers' },
        ],
      }),
    );

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('team-connectors-empty-add-button')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId('team-connectors-empty-add-button'));

    const modal = await screen.findByRole('dialog');
    fireEvent.change(within(modal).getByTestId('team-connector-name-input'), {
      target: { value: 'acme_mcp' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-url-input'), {
      target: { value: 'https://internal.example.com/mcp' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-token-input'), {
      target: { value: 'bad-token' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(within(modal).getByTestId('team-connector-error-name')).toHaveTextContent(
        '已存在同名连接器，请更换名称。',
      );
      expect(within(modal).getByTestId('team-connector-error-url')).toHaveTextContent(
        '出于安全限制，无法连接内网或非公网地址。',
      );
      expect(within(modal).getByTestId('team-connector-error-headers')).toHaveTextContent(
        '请求头名称或内容无效，或使用了系统禁止的请求头。',
      );
    });
  });

  it('asks for a refresh and keeps the form when the reload after a 409 fails', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock
      .mockResolvedValueOnce({ revision: 5, reserved_names: [], connectors: [shared] })
      .mockRejectedValue(makeApiError(500, { code: 'internal_error' }));
    mocks.updateTeamMock.mockRejectedValueOnce(
      makeApiError(409, { code: 'revision_conflict', current_revision: 6 }),
    );

    renderPanel();

    fireEvent.click(await screen.findByTestId(`team-connector-edit-${shared.id}`));
    const modal = await screen.findByRole('dialog');
    fireEvent.change(within(modal).getByTestId('team-connector-description-input'), {
      target: { value: '我改的说明' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(within(modal).getByTestId('team-connector-modal-notice')).toHaveTextContent(
        '刚被别人改过，请刷新',
      );
    });
    expect(within(modal).getByTestId('team-connector-description-input')).toHaveValue('我改的说明');
  });

  it('reloads latest connector snapshot and clears credentials on 409 revision_conflict in modal, then retries with new revision', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    const updatedByOther: TeamConnectorItem = {
      ...shared,
      url: 'https://other-admin.example.com/mcp',
      description: '别人刚改过的说明',
      connector_revision: 2,
    };
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock
      .mockResolvedValueOnce({
        revision: 5,
        reserved_names: [],
        connectors: [shared],
      })
      .mockResolvedValueOnce({
        revision: 6,
        reserved_names: [],
        connectors: [updatedByOther],
      })
      .mockResolvedValue({
        revision: 7,
        reserved_names: [],
        connectors: [{ ...updatedByOther, description: '重新修改后的说明' }],
      });
    mocks.updateTeamMock
      .mockRejectedValueOnce(makeApiError(409, { code: 'revision_conflict', current_revision: 6 }))
      .mockResolvedValueOnce({
        revision: 7,
        connector: { ...updatedByOther, description: '重新修改后的说明' },
      });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-edit-${shared.id}`)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-edit-${shared.id}`));
    const modal = await screen.findByRole('dialog');

    fireEvent.change(within(modal).getByTestId('team-connector-token-input'), {
      target: { value: 'old-url-token' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(within(modal).getByTestId('team-connector-modal-notice')).toHaveTextContent(
        '刚被别人改过，已载入最新内容，请重新修改',
      );
    });
    expect(within(modal).getByTestId('team-connector-url-input')).toHaveValue(updatedByOther.url);
    expect(within(modal).getByTestId('team-connector-description-input')).toHaveValue(
      updatedByOther.description,
    );
    expect(within(modal).getByTestId('team-connector-token-input')).toHaveValue('');
    expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
    expect(mocks.fetchTeamMock).toHaveBeenCalledTimes(2);

    // Retry with new revision (6) and keep existing credentials on the reloaded URL
    fireEvent.change(within(modal).getByTestId('team-connector-description-input'), {
      target: { value: '重新修改后的说明' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(mocks.updateTeamMock).toHaveBeenLastCalledWith(shared.id, {
        expected_revision: 6,
        name: updatedByOther.name,
        auth: 'shared',
        description: '重新修改后的说明',
      });
    });
  });

  it('closes modal with deleted notice when 409 reload finds connector removed', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock
      .mockResolvedValueOnce({
        revision: 5,
        reserved_names: [],
        connectors: [shared],
      })
      .mockResolvedValue({
        revision: 6,
        reserved_names: [],
        connectors: [],
      });
    mocks.updateTeamMock.mockRejectedValueOnce(
      makeApiError(409, { code: 'revision_conflict', current_revision: 6 }),
    );

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-edit-${shared.id}`)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-edit-${shared.id}`));
    const modal = await screen.findByRole('dialog');
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getByTestId('team-connectors-feedback')).toHaveTextContent(
        '该连接器已被删除，已刷新列表。',
      );
    });
  });

  it('invalidates previously typed token when URL changes and compares raw trimmed URL strings', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: [],
      connectors: [shared],
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-edit-${shared.id}`)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-edit-${shared.id}`));
    const modal = await screen.findByRole('dialog');

    // Type token first, then change URL to a path that canonicalizes equal on client rules before
    fireEvent.change(within(modal).getByTestId('team-connector-token-input'), {
      target: { value: 'token-for-old-url' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-url-input'), {
      target: { value: 'https://docs.example.com/team/../mcp' },
    });

    // Token must be cleared and re-fill hint shown
    expect(within(modal).getByTestId('team-connector-token-input')).toHaveValue('');
    expect(within(modal).getByText(/地址已更改，需要重新填写凭据。/)).toBeInTheDocument();
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));
    expect(await within(modal).findByTestId('team-connector-error-headers')).toBeInTheDocument();
    expect(mocks.updateTeamMock).not.toHaveBeenCalled();
  });

  it('treats 409 decrypt_failed as generic error and handles 503 encryption_key_unconfigured', async () => {
    const shared = SAMPLE_CONNECTORS[0];
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: [],
      connectors: [shared],
    });
    mocks.updateTeamMock.mockRejectedValueOnce(makeApiError(409, { code: 'decrypt_failed' }));

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`));

    await waitFor(() => {
      const feedback = screen.getByTestId('team-connectors-feedback');
      expect(feedback).toHaveTextContent('保存失败，请稍后重试。');
      expect(feedback).not.toHaveTextContent('刚被别人改过');
    });

    // 503 encryption_key_unconfigured on team connector mutation
    mocks.updateTeamMock.mockRejectedValueOnce(
      makeApiError(503, { code: 'encryption_key_unconfigured' }),
    );
    fireEvent.click(screen.getByTestId(`team-connector-enabled-toggle-${shared.id}`));
    await waitFor(() => {
      expect(screen.getByTestId('team-connectors-feedback')).toHaveTextContent(
        '当前部署尚未配置加密主密钥',
      );
    });

    // 503 encryption_key_unconfigured on built-in research source mutation
    mocks.updateMock.mockRejectedValueOnce(
      makeApiError(503, { code: 'encryption_key_unconfigured' }),
    );
    fireEvent.click(screen.getByTestId('data-source-toggle-acme-notes'));
    await waitFor(() => {
      expect(screen.getByTestId('data-source-access-feedback')).toHaveTextContent(
        '当前部署尚未配置加密主密钥',
      );
    });
  });

  it('supports shared MCP header choices and does not retain plaintext credentials in mutation cache', async () => {
    mocks.fetchMock.mockResolvedValue({
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    });
    mocks.fetchTeamMock.mockResolvedValue({
      revision: 5,
      reserved_names: [],
      connectors: [],
    });
    mocks.createTeamMock.mockResolvedValueOnce({
      revision: 6,
      connector: SAMPLE_CONNECTORS[0],
    });

    const { queryClient } = renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('team-connectors-empty-add-button')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId('team-connectors-empty-add-button'));

    const modal = await screen.findByRole('dialog');
    fireEvent.change(within(modal).getByTestId('team-connector-name-input'), {
      target: { value: 'api_key_svc' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-url-input'), {
      target: { value: 'https://api.example.com/mcp' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-header-choice-primary'), {
      target: { value: 'x-api-key' },
    });
    fireEvent.change(within(modal).getByTestId('team-connector-token-input'), {
      target: { value: 'super-secret-x-api-key' },
    });
    fireEvent.click(within(modal).getByTestId('team-connector-modal-submit'));

    await waitFor(() => {
      expect(mocks.createTeamMock).toHaveBeenCalledWith({
        expected_revision: 5,
        name: 'api_key_svc',
        url: 'https://api.example.com/mcp',
        auth: 'shared',
        enabled: true,
        description: '',
        headers: { 'X-API-Key': 'super-secret-x-api-key' },
      });
    });

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });

    // No plaintext credentials left in MutationCache after settle
    const cachedSerialized = JSON.stringify(
      queryClient.getMutationCache().getAll().map((m) => m.state.variables ?? null),
    );
    expect(cachedSerialized).not.toContain('super-secret-x-api-key');
  });
});
