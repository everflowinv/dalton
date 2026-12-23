import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import i18n from '@/i18n';
import { orgWords } from '@/lib/accountRules';
import { OrgConnectorsSection } from '@/pages/Plugins/components/connectors/OrgConnectors';
import { McpServerRow } from '@/pages/ChatAgent/components/mcp/McpServerRow';
import type { EffectiveServer, OrgConnector } from '@/pages/ChatAgent/utils/api';

const mocks = vi.hoisted(() => ({
  isMultiUserAuth: true,
  organization: null as { id: string; name: string } | null,
  getOrgConnectors: vi.fn<() => Promise<OrgConnector[]>>(),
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

const rowHandlers = () => ({
  onToggle: vi.fn(),
  onEdit: vi.fn(),
  onDiscover: vi.fn(),
  onSetupSecret: vi.fn(),
  onManageInPlugins: vi.fn(),
});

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
    mocks.getOrgConnectors.mockResolvedValue([makeConnector({ auth: 'shared' })]);

    renderWithClient(<OrgConnectorsSection />);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(screen.getByText('由Everflow设置')).toBeInTheDocument();
    expect(screen.queryByText('组织')).not.toBeInTheDocument();
  });

  it('fetches and renders section with "由团队管理员设置" for external members without organization', async () => {
    mocks.organization = null;
    mocks.getOrgConnectors.mockResolvedValue([makeConnector()]);

    renderWithClient(<OrgConnectorsSection />);

    expect(await screen.findByText('团队')).toBeInTheDocument();
    expect(screen.getByText('由团队管理员设置')).toBeInTheDocument();
    expect(mocks.getOrgConnectors).toHaveBeenCalledTimes(1);
  });

  it('uses English team copy for external members and hides organization wording on error', async () => {
    await i18n.changeLanguage('en-US');
    mocks.organization = null;
    mocks.getOrgConnectors.mockResolvedValueOnce([makeConnector()]);

    const { unmount } = renderWithClient(<OrgConnectorsSection />);
    expect(await screen.findByText('Team')).toBeInTheDocument();
    expect(screen.getByText('Set up by your team admin')).toBeInTheDocument();
    unmount();

    mocks.getOrgConnectors.mockRejectedValueOnce(new Error('503'));
    renderWithClient(<OrgConnectorsSection />);
    expect(await screen.findByText("Team connectors can't be read right now.")).toBeInTheDocument();
    expect(screen.queryByText(/organization/i)).not.toBeInTheDocument();
  });

  it('uses team unreadable copy without "组织" in zh-CN multi-user mode', async () => {
    mocks.organization = null;
    mocks.getOrgConnectors.mockRejectedValueOnce(new Error('503'));

    renderWithClient(<OrgConnectorsSection />);
    expect(await screen.findByText('暂时无法读取团队连接器。')).toBeInTheDocument();
    expect(screen.queryByText(/组织/)).not.toBeInTheDocument();
  });

  it('keeps upstream "组织" copy when not in multi-user mode', async () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = { id: 'org-1', name: 'Acme' };
    mocks.getOrgConnectors.mockResolvedValue([makeConnector({ auth: 'shared' })]);

    renderWithClient(<OrgConnectorsSection />);

    expect(await screen.findByText('组织')).toBeInTheDocument();
    expect(screen.getByText('由Acme设置')).toBeInTheDocument();
    expect(screen.queryByText('团队')).not.toBeInTheDocument();
  });

  it('does not fetch or render without organization outside multi-user mode', () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = null;

    const { container } = renderWithClient(<OrgConnectorsSection />);
    expect(container).toBeEmptyDOMElement();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });
});

describe('McpServerRow — team connector badge and sign-in button', () => {
  it('shows "团队" badge and sign-in button for never-connected member connector', async () => {
    mocks.getOrgConnectors.mockResolvedValue([
      makeConnector({ name: 'bloomberg_mcp', auth: 'member', connection_status: null }),
    ]);
    const h = rowHandlers();

    renderWithClient(<McpServerRow server={makeServer({ name: 'bloomberg_mcp' })} {...h} />);

    expect(screen.getByText('团队')).toBeInTheDocument();
    const button = await screen.findByRole('button', { name: '在插件页登录' });
    fireEvent.click(button);
    expect(h.onManageInPlugins).toHaveBeenCalledTimes(1);
  });

  it('hides sign-in button for connected member and shared team connectors', async () => {
    mocks.getOrgConnectors.mockResolvedValue([
      makeConnector({ name: 'connected_member', auth: 'member', connection_status: 'connected' }),
      makeConnector({ id: 'tc-shared', name: 'shared_conn', auth: 'shared', connection_status: null }),
    ]);

    renderWithClient(
      <>
        <McpServerRow
          server={makeServer({ name: 'connected_member', status: 'connected', oauth_status: 'connected' })}
          {...rowHandlers()}
        />
        <McpServerRow
          server={makeServer({ name: 'shared_conn', status: 'connected' })}
          {...rowHandlers()}
        />
      </>,
    );

    await waitFor(() => {
      expect(mocks.getOrgConnectors).toHaveBeenCalledTimes(1);
    });
    expect(screen.queryByRole('button', { name: '在插件页登录' })).not.toBeInTheDocument();
  });

  it('makes no request for a row whose sign-in is already connected', () => {
    renderWithClient(
      <McpServerRow
        server={makeServer({ name: 'connected_member', status: 'connected', oauth_status: 'connected' })}
        {...rowHandlers()}
      />,
    );

    expect(screen.getByText('团队')).toBeInTheDocument();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });

  it('keeps upstream badge and makes no request outside multi-user mode', () => {
    mocks.isMultiUserAuth = false;
    mocks.organization = { id: 'org-1', name: 'Acme' };

    renderWithClient(<McpServerRow server={makeServer({ name: 'acme_conn' })} {...rowHandlers()} />);

    expect(screen.getByText('账户')).toBeInTheDocument();
    expect(screen.queryByText('团队')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '在插件页登录' })).not.toBeInTheDocument();
    expect(mocks.getOrgConnectors).not.toHaveBeenCalled();
  });
});
