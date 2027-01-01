import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import React from 'react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import i18n from '@/i18n';
import { orgWords } from '@/lib/accountRules';
import { OrgConnectorsSection } from '@/pages/Plugins/components/connectors/OrgConnectors';
import { ConnectorsTab } from '@/pages/ChatAgent/components/workspaceSettings/ConnectorsTab';
import type { EffectiveServer, EffectiveServerList, OrgConnector } from '@/pages/ChatAgent/utils/api';

const mocks = vi.hoisted(() => ({
  isMultiUserAuth: true,
  organization: null as { id: string; name: string } | null,
  getOrgConnectors: vi.fn<() => Promise<OrgConnector[]>>(),
  getWorkspaceMcpServers: vi.fn<(workspaceId: string) => Promise<EffectiveServerList>>(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    tier: mocks.isMultiUserAuth ? (mocks.organization ? 'internal' : 'external') : 'admin',
    status: 'ready',
    authMode: mocks.isMultiUserAuth ? 'local' : 'oss',
    isPlatform: !mocks.isMultiUserAuth,
    isKnown: true,
    isConfirming: false,
    isMultiUserAuth: mocks.isMultiUserAuth,
    isSingleUserOss: !mocks.isMultiUserAuth,
    isAdmin: !mocks.isMultiUserAuth,
    isInternal: !!mocks.organization,
    isExternal: mocks.isMultiUserAuth && !mocks.organization,
  }),
}));

vi.mock('@/hooks/useAccount', () => ({
  useAccount: () => ({
    organization: mocks.organization,
    policy: null,
    unknown: false,
    suspended: false,
    teams: [],
    organizationName: mocks.organization?.name ?? null,
    organizationLabel: mocks.organization?.name ?? 'your organization',
    orgT: (key: string, values?: Record<string, unknown>) =>
      orgWords(i18n.t.bind(i18n), mocks.organization?.name ?? null, key, values),
    setterName: () => ({ start: '', mid: '' }),
  }),
}));

vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/utils/api')>();
  return {
    ...actual,
    getOrgConnectors: (...args: Parameters<typeof actual.getOrgConnectors>) =>
      mocks.getOrgConnectors(...args),
    getWorkspaceMcpServers: (workspaceId: string) => mocks.getWorkspaceMcpServers(workspaceId),
  };
});

vi.mock('@/components/ui/dropdown-menu', () => ({
  DropdownMenu: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DropdownMenuTrigger: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DropdownMenuContent: ({ children }: { children: React.ReactNode }) => (
    <div role="menu">{children}</div>
  ),
  DropdownMenuItem: ({
    children,
    onSelect,
    disabled,
  }: {
    children: React.ReactNode;
    onSelect?: () => void;
    disabled?: boolean;
  }) => (
    <button
      role="menuitem"
      aria-disabled={disabled ? 'true' : undefined}
      onClick={() => {
        if (!disabled) onSelect?.();
      }}
    >
      {children}
    </button>
  ),
  DropdownMenuLabel: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DropdownMenuSeparator: () => <hr />,
}));

function makeConnector(overrides: Partial<OrgConnector> = {}): OrgConnector {
  return {
    id: 'tc-0123456789abcdef01234567',
    name: 'bloomberg_mcp',
    description: 'Team connector',
    auth: 'member',
    connection_status: null,
    disabled_workspace_ids: [],
    managed: true,
    discovery: 'pending',
    tool_count: 0,
    ...overrides,
  };
}

function makeServer(overrides: Partial<EffectiveServer> = {}): EffectiveServer {
  return {
    name: 'bloomberg_mcp',
    origin: 'org',
    transport: 'http',
    enabled: true,
    editable: false,
    status: 'pending',
    error: '',
    tool_count: 0,
    tools: [],
    missing_secrets: [],
    env_refs: [],
    header_refs: [],
    description: '',
    instruction: '',
    tool_exposure_mode: 'summary',
    command: null,
    args: [],
    url: null,
    config_version: 1,
    oauth_status: null,
    ...overrides,
  };
}

function renderWithClient(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: 0 },
    },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(async () => {
  vi.clearAllMocks();
  mocks.isMultiUserAuth = true;
  mocks.organization = null;
  mocks.getOrgConnectors.mockResolvedValue([]);
  await i18n.changeLanguage('zh-CN');
});

afterEach(async () => {
  await i18n.changeLanguage('en-US');
});

describe('OrgConnectorsSection — Dalton multi-user copy and external access', () => {
  it('shows "团队" heading for internal members in multi-user mode', async () => {
    mocks.organization = { id: 'org-1', name: 'Everflow' };
    const connector = makeConnector({ auth: 'shared' });
    mocks.getOrgConnectors.mockResolvedValue([connector]);

    renderWithClient(<OrgConnectorsSection connectors={[connector]} />);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(screen.getByText('由 Everflow 设置')).toBeInTheDocument();
    expect(screen.queryByText('组织')).not.toBeInTheDocument();
  });

  it('fetches and renders section with "由团队管理员设置" for external members without organization', async () => {
    mocks.organization = null;
    const connector = makeConnector();
    mocks.getOrgConnectors.mockResolvedValue([connector]);

    renderWithClient(<OrgConnectorsSection connectors={[connector]} />);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(screen.getByText('由团队管理员设置')).toBeInTheDocument();
    expect(mocks.getOrgConnectors).toHaveBeenCalledTimes(1);
  });

  it('uses English team copy for external members and hides organization wording on error', async () => {
    await i18n.changeLanguage('en-US');
    mocks.organization = null;
    const connector = makeConnector();
    mocks.getOrgConnectors.mockResolvedValueOnce([connector]);

    const { unmount } = renderWithClient(<OrgConnectorsSection connectors={[connector]} />);
    expect(await screen.findByText('Team')).toBeInTheDocument();
    expect(screen.getByText('Set up by your team admin')).toBeInTheDocument();
    unmount();

    mocks.getOrgConnectors.mockRejectedValueOnce(new Error('503'));
    renderWithClient(<OrgConnectorsSection connectors={[]} />);
    expect(await screen.findByText("Team connectors can't be read right now.")).toBeInTheDocument();
    expect(screen.queryByText(/organization/i)).not.toBeInTheDocument();
  });

  it('uses team unreadable copy without "组织" in zh-CN multi-user mode', async () => {
    mocks.organization = null;
    mocks.getOrgConnectors.mockRejectedValueOnce(new Error('503'));

    renderWithClient(<OrgConnectorsSection connectors={[]} />);
    expect(await screen.findByText('暂时无法读取团队连接器。')).toBeInTheDocument();
    expect(screen.queryByText(/组织/)).not.toBeInTheDocument();
  });

  it('keeps upstream "组织" copy when not in multi-user mode', async () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = { id: 'org-1', name: 'Acme' };
    const connector = makeConnector({ auth: 'shared' });
    mocks.getOrgConnectors.mockResolvedValue([connector]);

    renderWithClient(<OrgConnectorsSection connectors={[connector]} />);

    expect(await screen.findByText('组织')).toBeInTheDocument();
    expect(screen.getByText('由 Acme 设置')).toBeInTheDocument();
    expect(screen.queryByText('团队')).not.toBeInTheDocument();
  });

  it('does not fetch or render without organization outside multi-user mode', () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = null;

    const { container } = renderWithClient(<OrgConnectorsSection connectors={[]} />);
    expect(container).toBeEmptyDOMElement();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });
});

describe('ConnectorsTab: the team connectors of a workspace', () => {
  const renderTab = (servers: EffectiveServer[]) => {
    mocks.getWorkspaceMcpServers.mockResolvedValue({ servers, sandbox_running: true, max_servers: 20, config_version: 1 });
    renderWithClient(
      <MemoryRouter>
        <ConnectorsTab workspaceId="ws-1" workspaceName="Research" onClose={vi.fn()} onCovered={vi.fn()} />
      </MemoryRouter>,
    );
  };

  it('offers the sign-in of a member connector never signed in to, under the team heading', async () => {
    mocks.getOrgConnectors.mockResolvedValue([makeConnector({ auth: 'member', connection_status: null })]);
    renderTab([makeServer()]);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /登录/ })).toBeInTheDocument();
  });

  it('offers none for a shared connector or one switched off', async () => {
    mocks.getOrgConnectors.mockResolvedValue([
      makeConnector({ id: 'tc-shared', name: 'shared_conn', auth: 'shared' }),
      makeConnector({ name: 'off_conn', auth: 'member' }),
    ]);
    renderTab([makeServer({ name: 'shared_conn', status: 'connected' }), makeServer({ name: 'off_conn', enabled: false })]);

    await waitFor(() => expect(mocks.getOrgConnectors).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('button', { name: /登录/ })).not.toBeInTheDocument();
  });

  it('asks for nothing more when every sign-in is made', async () => {
    renderTab([makeServer({ status: 'connected', oauth_status: 'connected' })]);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });

  it("keeps upstream's heading outside multi-user mode", async () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = { id: 'org-1', name: 'Acme' };
    renderTab([makeServer({ name: 'acme_conn' })]);

    expect(await screen.findByText('组织')).toBeInTheDocument();
    expect(screen.queryByText('团队')).not.toBeInTheDocument();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });
});
