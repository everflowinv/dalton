import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { ApiError } from '@/api/client';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import {
  WorkspaceSharingModal,
  type WorkspaceSettingsResponse,
  type WorkspaceSharingResponse,
} from '../WorkspaceSharingModal';

const WS_OWN = '11111111-1111-4111-8111-111111111111';
const WS_HOME = '99999999-9999-4999-8999-999999999999';

const h = vi.hoisted(() => ({
  identity: {
    tier: 'admin',
    status: 'ready',
    authMode: 'local',
    isPlatform: false,
    isKnown: true,
    isConfirming: false,
    isMultiUserAuth: true,
    isSingleUserOss: false,
    isAdmin: true,
    isInternal: true,
    isExternal: false,
    canActAsOwner: true,
    canPublishPublic: true,
    canInvite: true,
    isTeamCredentialsShared: true,
    canManageCredentials: true,
    isPm: true,
    colleagueSharingEnabled: true,
  } as CallerIdentitySnapshot,
  revalidate: vi.fn(async () => undefined),
  fetchWorkspaceSharing: vi.fn<(wsId: string) => Promise<WorkspaceSharingResponse>>(),
  updateWorkspaceSharing: vi.fn<
    (wsId: string, payload: { shared: boolean }) => Promise<WorkspaceSharingResponse>
  >(),
  fetchWorkspaceSettings: vi.fn<(wsId: string) => Promise<WorkspaceSettingsResponse>>(),
  updateWorkspaceSettings: vi.fn<
    (wsId: string, payload: { team_memory_enabled: boolean }) => Promise<WorkspaceSettingsResponse>
  >(),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(
    actual.CAPABILITY_IDS.filter(
      (id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id),
    ),
  );
  const everflow = {
    capabilities,
    hasCapability: (req: import('@/hooks/useCapabilities').CapabilityRequirement) =>
      actual.hasRequiredCapability(capabilities, req),
    capabilityState: (id: import('@/hooks/useCapabilities').CapabilityId) =>
      capabilities.has(id) ? ('on' as const) : ('off' as const),
    status: 'ready' as const,
  };
  return {
    ...actual,
    useCapabilities: (options?: { enabled?: boolean }) => {
      const result = actual.useCapabilities(options);
      return result.isLoaded ? result : { ...result, ...everflow };
    },
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (): CallerIdentity => ({
    ...h.identity,
    getLatestIdentity: () => ({ ...h.identity }),
    isConfirmingNow: () => h.identity.isConfirming,
    revalidate: h.revalidate,
  }),
}));

vi.mock('../../../utils/api/workspaces', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../utils/api/workspaces')>();
  return {
    ...actual,
    fetchWorkspaceSharing: (wsId: string) => h.fetchWorkspaceSharing(wsId),
    updateWorkspaceSharing: (wsId: string, payload: { shared: boolean }) =>
      h.updateWorkspaceSharing(wsId, payload),
    fetchWorkspaceSettings: (wsId: string) => h.fetchWorkspaceSettings(wsId),
    updateWorkspaceSettings: (wsId: string, payload: { team_memory_enabled: boolean }) =>
      h.updateWorkspaceSettings(wsId, payload),
  };
});

const STABLE_OWN_SHARING: WorkspaceSharingResponse = {
  workspace_id: WS_OWN,
  shared: false,
  is_home: false,
  can_edit: true,
  can_edit_team_memory: true,
  owner_external: false,
  updated_by: 'u-own',
  updated_at: '2026-12-23T00:00:00Z',
};

const STABLE_OWN_SETTINGS: WorkspaceSettingsResponse = {
  workspace_id: WS_OWN,
  team_memory_enabled: false,
  is_home: false,
  can_edit: true,
  can_edit_team_memory: true,
  owner_external: false,
  updated_by: null,
  updated_at: null,
};

describe('WorkspaceSharingModal (single switch)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.identity = {
      ...h.identity,
      tier: 'admin',
      status: 'ready',
      isConfirming: false,
      isAdmin: true,
      isInternal: true,
      isExternal: false,
      canActAsOwner: true,
    };
    h.fetchWorkspaceSharing.mockResolvedValue(STABLE_OWN_SHARING);
    h.updateWorkspaceSharing.mockImplementation(async (_wsId, payload) => ({
      ...STABLE_OWN_SHARING,
      shared: payload.shared,
    }));
    h.fetchWorkspaceSettings.mockResolvedValue(STABLE_OWN_SETTINGS);
    h.updateWorkspaceSettings.mockImplementation(async (_wsId, payload) => ({
      ...STABLE_OWN_SETTINGS,
      team_memory_enabled: payload.team_memory_enabled,
    }));
  });

  it('renders a single sharing switch using ToggleSwitch and saves only { shared }', async () => {
    const queryClient = createTestQueryClient();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient,
    });

    const section = await screen.findByTestId('workspace-sharing-section');
    expect(section).toBeInTheDocument();
    expect(screen.queryByTestId('sharing-cos-fieldset')).toBeNull();
    expect(screen.queryByTestId('sharing-web-fieldset')).toBeNull();

    const toggle = screen.getByTestId('workspace-sharing-switch');
    expect(toggle).toHaveAttribute('aria-checked', 'false');

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(screen.getByTestId('sharing-save-btn'));
    await waitFor(() => {
      expect(h.updateWorkspaceSharing).toHaveBeenCalledWith(WS_OWN, { shared: true });
    });
    expect(h.updateWorkspaceSettings).not.toHaveBeenCalled();
    expect(queryClient.getQueryData<WorkspaceSharingResponse>(queryKeys.dalton.sharing(WS_OWN))?.shared).toBe(true);
  });

  it('hides the sharing section and modal on Home workspace', async () => {
    h.fetchWorkspaceSharing.mockResolvedValue({
      ...STABLE_OWN_SHARING,
      workspace_id: WS_HOME,
      is_home: true,
      can_edit: false,
      can_edit_team_memory: false,
    });
    h.fetchWorkspaceSettings.mockResolvedValue({
      ...STABLE_OWN_SETTINGS,
      workspace_id: WS_HOME,
      is_home: true,
      can_edit: false,
      can_edit_team_memory: false,
    });
    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_HOME} open onOpenChange={onOpenChange} />, {
      queryClient: createTestQueryClient(),
    });

    await waitFor(() => {
      expect(h.fetchWorkspaceSharing).toHaveBeenCalledWith(WS_HOME);
    });
    await waitFor(() => {
      expect(screen.queryByTestId('workspace-sharing-section')).toBeNull();
      expect(screen.queryByTestId('workspace-sharing-modal')).toBeNull();
    });
  });

  it('hides the sharing section and team memory section for external owner workspaces', async () => {
    h.fetchWorkspaceSharing.mockResolvedValue({
      ...STABLE_OWN_SHARING,
      shared: false,
      can_edit: false,
      can_edit_team_memory: false,
      owner_external: true,
    });
    h.fetchWorkspaceSettings.mockResolvedValue({
      ...STABLE_OWN_SETTINGS,
      can_edit: false,
      can_edit_team_memory: false,
      owner_external: true,
    });
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient: createTestQueryClient(),
    });

    await waitFor(() => {
      expect(h.fetchWorkspaceSharing).toHaveBeenCalledWith(WS_OWN);
    });
    await waitFor(() => {
      expect(screen.queryByTestId('workspace-sharing-section')).toBeNull();
      expect(screen.queryByTestId('workspace-team-memory-section')).toBeNull();
    });
  });

  it('keeps Team Memory switch working independently without calling sharing PUT', async () => {
    const queryClient = createTestQueryClient();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient,
    });

    const teamMemorySwitch = await screen.findByTestId('workspace-team-memory-switch');
    expect(teamMemorySwitch).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(teamMemorySwitch);
    expect(teamMemorySwitch).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(screen.getByTestId('sharing-save-btn'));
    await waitFor(() => {
      expect(h.updateWorkspaceSettings).toHaveBeenCalledWith(WS_OWN, { team_memory_enabled: true });
    });
    expect(h.updateWorkspaceSharing).not.toHaveBeenCalled();
  });

  it('shows save error and stays open when PUT /sharing fails with 500', async () => {
    h.updateWorkspaceSharing.mockRejectedValue(
      new ApiError('Server Error', 'ERR_BAD_RESPONSE', { data: {}, status: 500, statusText: 'Server Error', headers: {} }),
    );
    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={onOpenChange} />, {
      queryClient: createTestQueryClient(),
    });

    fireEvent.click(await screen.findByTestId('workspace-sharing-switch'));
    fireEvent.click(screen.getByTestId('sharing-save-btn'));

    expect(await screen.findByTestId('workspace-sharing-save-error')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it('disables the sharing switch when can_edit is false or readOnly is true', async () => {
    h.fetchWorkspaceSharing.mockResolvedValue({
      ...STABLE_OWN_SHARING,
      shared: true,
      can_edit: false,
    });
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient: createTestQueryClient(),
    });

    const toggle = await screen.findByTestId('workspace-sharing-switch');
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });

  it('syncs unedited sharing switch when query refreshes inside an open modal', async () => {
    const queryClient = createTestQueryClient();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient,
    });

    const toggle = await screen.findByTestId('workspace-sharing-switch');
    expect(toggle).toHaveAttribute('aria-checked', 'false');

    queryClient.setQueryData(queryKeys.dalton.sharing(WS_OWN), {
      ...STABLE_OWN_SHARING,
      shared: true,
    });

    await waitFor(() => {
      expect(toggle).toHaveAttribute('aria-checked', 'true');
    });
  });

  it('blocks saving while caller identity is confirming', async () => {
    h.identity = {
      ...h.identity,
      status: 'loading',
      isConfirming: true,
    };
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient: createTestQueryClient(),
    });

    expect(await screen.findByTestId('workspace-sharing-identity-confirming')).toBeInTheDocument();
    expect(await screen.findByTestId('workspace-sharing-switch')).toBeDisabled();
    expect(screen.getByTestId('sharing-save-btn')).toBeDisabled();
  });

  it('hides sharing section when colleague_sharing capability is off while keeping team memory', async () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.dalton.capabilities(), {
      profile: 'everflow',
      capabilities: ['conversation_archive'],
      ticker_logos: false,
    });
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient,
    });

    expect(await screen.findByTestId('workspace-team-memory-section')).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-sharing-section')).toBeNull();
    expect(h.fetchWorkspaceSharing).not.toHaveBeenCalled();
  });

  it('blocks Esc and backdrop dismissal while save is in flight', async () => {
    let resolveSave!: (res: WorkspaceSharingResponse) => void;
    h.updateWorkspaceSharing.mockReturnValue(
      new Promise<WorkspaceSharingResponse>((resolve) => {
        resolveSave = resolve;
      }),
    );
    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={onOpenChange} />, {
      queryClient: createTestQueryClient(),
    });

    fireEvent.click(await screen.findByTestId('workspace-sharing-switch'));
    fireEvent.click(screen.getByTestId('sharing-save-btn'));

    await waitFor(() => {
      expect(h.updateWorkspaceSharing).toHaveBeenCalledWith(WS_OWN, { shared: true });
    });

    const roleDialog = screen.getByRole('dialog');
    fireEvent.keyDown(document, { key: 'Escape' });
    const backdrop = roleDialog.parentElement as HTMLElement;
    fireEvent.mouseDown(backdrop, { button: 0, clientX: 8, clientY: 8 });
    fireEvent.mouseUp(backdrop, { button: 0, clientX: 8, clientY: 8 });
    fireEvent.click(backdrop, { button: 0, clientX: 8, clientY: 8 });

    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(screen.getByTestId('workspace-sharing-modal')).toBeInTheDocument();

    resolveSave({ ...STABLE_OWN_SHARING, shared: true });
    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
  });

  it('keeps draft and retries only the failed item on partial save failure', async () => {
    h.updateWorkspaceSharing.mockResolvedValue({ ...STABLE_OWN_SHARING, shared: true });
    h.updateWorkspaceSettings
      .mockRejectedValueOnce(
        new ApiError('Server Error', 'ERR_BAD_RESPONSE', { data: {}, status: 500, statusText: 'Server Error', headers: {} }),
      )
      .mockResolvedValueOnce({ ...STABLE_OWN_SETTINGS, team_memory_enabled: true });

    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={onOpenChange} />, {
      queryClient: createTestQueryClient(),
    });

    fireEvent.click(await screen.findByTestId('workspace-sharing-switch'));
    fireEvent.click(await screen.findByTestId('workspace-team-memory-switch'));
    fireEvent.click(screen.getByTestId('sharing-save-btn'));

    expect(await screen.findByTestId('workspace-sharing-save-error')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(screen.getByTestId('workspace-team-memory-switch')).toHaveAttribute('aria-checked', 'true');
    expect(h.updateWorkspaceSharing).toHaveBeenCalledTimes(1);
    expect(h.updateWorkspaceSettings).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId('sharing-save-btn'));
    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(h.updateWorkspaceSharing).toHaveBeenCalledTimes(1);
    expect(h.updateWorkspaceSettings).toHaveBeenCalledTimes(2);
  });

  it('closes silently when PUT /sharing returns 404 and no other section remains', async () => {
    h.fetchWorkspaceSettings.mockRejectedValue(
      new ApiError('Not Found', 'ERR_BAD_REQUEST', { data: {}, status: 404, statusText: 'Not Found', headers: {} }),
    );
    h.updateWorkspaceSharing.mockRejectedValue(
      new ApiError('Not Found', 'ERR_BAD_REQUEST', { data: {}, status: 404, statusText: 'Not Found', headers: {} }),
    );
    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={onOpenChange} />, {
      queryClient: createTestQueryClient(),
    });

    fireEvent.click(await screen.findByTestId('workspace-sharing-switch'));
    fireEvent.click(screen.getByTestId('sharing-save-btn'));

    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(screen.queryByTestId('workspace-sharing-save-error')).toBeNull();
  });

  it('auto-closes when all modal sections disappear while open', async () => {
    const queryClient = createTestQueryClient();
    const onOpenChange = vi.fn();
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={onOpenChange} />, {
      queryClient,
    });

    expect(await screen.findByTestId('workspace-sharing-section')).toBeInTheDocument();

    queryClient.setQueryData(queryKeys.dalton.sharing(WS_OWN), {
      ...STABLE_OWN_SHARING,
      owner_external: true,
      can_edit: false,
      can_edit_team_memory: false,
    });
    queryClient.setQueryData(queryKeys.dalton.workspaceSettings(WS_OWN), {
      ...STABLE_OWN_SETTINGS,
      owner_external: true,
      can_edit: false,
      can_edit_team_memory: false,
    });

    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
  });

  it('disables the sharing switch and shows the own-computer reason when disabled_reason is own_computer', async () => {
    h.fetchWorkspaceSharing.mockResolvedValue({
      ...STABLE_OWN_SHARING,
      shared: false,
      can_edit: false,
      can_edit_team_memory: false,
      disabled_reason: 'own_computer',
    });
    h.fetchWorkspaceSettings.mockResolvedValue({
      ...STABLE_OWN_SETTINGS,
      can_edit: false,
      can_edit_team_memory: false,
    });
    renderWithProviders(<WorkspaceSharingModal workspaceId={WS_OWN} open onOpenChange={vi.fn()} />, {
      queryClient: createTestQueryClient(),
    });

    const toggle = await screen.findByTestId('workspace-sharing-switch');
    expect(toggle).toBeDisabled();
    expect(screen.getByTestId('sharing-save-btn')).toBeDisabled();
    expect(screen.getByTestId('workspace-sharing-disabled-reason')).toBeVisible();
  });
});
