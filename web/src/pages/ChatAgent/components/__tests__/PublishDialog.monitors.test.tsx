import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api/client';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import { runAuthResets } from '@/lib/authResets';
import { queryKeys } from '@/lib/queryKeys';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import type { Artifact, ArtifactStatus, Workspace } from '@/types/api';

const tierState = vi.hoisted(() => ({
  callerTier: 'internal' as 'external' | 'internal' | 'admin' | 'unknown',
  status: 'ready' as 'loading' | 'ready' | 'error',
  isConfirming: false,
  colleagueSharingEnabled: true,
  isMobile: false,
  revalidate: vi.fn(async () => undefined),
}));

function buildIdentitySnapshot(): CallerIdentitySnapshot {
  const ready = tierState.status === 'ready' && tierState.callerTier !== 'unknown';
  const tier = ready ? tierState.callerTier : 'unknown';
  return {
    tier,
    status: tierState.status,
    authMode: ready ? 'local' : null,
    isPlatform: false,
    isKnown: ready,
    isConfirming: tierState.isConfirming,
    isMultiUserAuth: ready,
    isSingleUserOss: false,
    isAdmin: ready && tier === 'admin',
    isInternal: ready && (tier === 'admin' || tier === 'internal'),
    isExternal: ready && tier === 'external',
    canActAsOwner: ready && (tier === 'admin' || tier === 'internal'),
    canPublishPublic: ready && tier === 'admin',
    canInvite: ready && (tier === 'admin' || tier === 'internal'),
    isTeamCredentialsShared: true,
    canManageCredentials: ready && tier === 'admin',
    isPm: ready && tier === 'admin',
    colleagueSharingEnabled: tierState.colleagueSharingEnabled,
  };
}

// DALTON-HOOK(standalone-core): Everflow capability fallback
// With no capability answer seeded in the query cache, read the capabilities an
// Everflow deployment reports (every capability except the opt-in ones): the
// test build is an upstream one, which turns Dalton-only capabilities off.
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
      (capabilities.has(id) ? 'on' as const : 'off' as const),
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
    ...buildIdentitySnapshot(),
    getLatestIdentity: () => buildIdentitySnapshot(),
    isConfirmingNow: () => tierState.isConfirming,
    revalidate: tierState.revalidate,
  }),
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => tierState.isMobile,
  getIsMobileSnapshot: () => tierState.isMobile,
}));

const workspaceState = vi.hoisted(() => ({
  data: {
    status: 'running',
    name: 'ws-1',
    auto_publish_paused: false,
    auto_publish_pause_token: null as string | null,
  },
  requestedIds: [] as Array<string | null | undefined>,
}));

vi.mock('@/config/daltonAuth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config/daltonAuth')>();
  return {
    ...actual,
    isDaltonAuth: true,
    DALTON_AUTH_MODE: 'local' as const,
  };
});

vi.mock('@/hooks/useTeamCredentials', () => ({
  fetchTeamCredentialsStatus: vi.fn(async () => ({
    sharing: 'team',
    enabled: true,
    holder_user_id: null,
    credential_user_id: 'u-1',
    is_pm: tierState.callerTier === 'admin',
    can_disconnect: tierState.callerTier === 'admin',
    can_invite: tierState.callerTier !== 'external',
    caller_tier: tierState.callerTier,
    colleague_sharing_enabled: tierState.colleagueSharingEnabled,
    auth_mode: 'local',
  })),
  useTeamCredentials: () => ({
    isShared: true,
    canDisconnect: tierState.callerTier === 'admin',
    canManage: tierState.callerTier === 'admin',
    isPm: tierState.callerTier === 'admin',
    canInvite: tierState.callerTier !== 'external',
    callerTier: tierState.callerTier,
    callerTierPending: false,
    callerTierError: false,
    colleagueSharingEnabled: tierState.colleagueSharingEnabled,
  }),
}));

vi.mock('@/components/ui/use-toast', async (importOriginal) => {
  const orig = await importOriginal<typeof import('@/components/ui/use-toast')>();
  return { ...orig, toast: vi.fn<typeof orig.toast>() };
});

vi.mock('../viewers/html/BridgedFrame', () => ({
  BridgedFrame: ({ onUnbridged }: { onUnbridged?: () => void }) => {
    React.useEffect(() => {
      onUnbridged?.();
    });
    return null;
  },
}));

vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('@/pages/ChatAgent/utils/api')>();
  const answer = vi.fn<typeof orig.readWorkspaceFile>(async () => ({
    content: '<html><body><h1>Monitor</h1></body></html>',
    mime: 'text/html',
    truncated: false,
    from: { kind: 'live' },
  }));
  return {
    ...orig,
    getWorkspace: vi.fn<typeof orig.getWorkspace>(),
    listWorkspaceFiles: vi.fn<typeof orig.listWorkspaceFiles>(async () => ({
      files: ['results/report.html'],
      from: { kind: 'live' },
      truncated: false,
    })),
    readWorkspaceFile: answer,
    readWorkspaceFileFull: answer as unknown as typeof orig.readWorkspaceFileFull,
    writeWorkspaceFile: vi.fn<typeof orig.writeWorkspaceFile>(),
    downloadWorkspaceFileAsArrayBuffer: vi.fn<typeof orig.downloadWorkspaceFileAsArrayBuffer>(),
    triggerFileDownload: vi.fn<typeof orig.triggerFileDownload>(),
    resolveWorkspaceFile: vi.fn<typeof orig.resolveWorkspaceFile>(),
    getPreviewUrl: vi.fn<typeof orig.getPreviewUrl>(),
  };
});
vi.mock('@/hooks/useWorkspace', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useWorkspace')>();
  return {
    ...actual,
    useWorkspace: (id: string | null | undefined) => {
      workspaceState.requestedIds.push(id);
      return actual.useWorkspace(id);
    },
  };
});
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark' }),
}));
vi.mock('@/hooks/useWorkspaceFileGrant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useWorkspaceFileGrant')>();
  type GrantRefetch = ReturnType<typeof actual.useWorkspaceFileGrant>['refetch'];
  return {
    useWorkspaceFileGrant: () => ({
      data: { prefix: '/api/v1/wsfiles/g/grant-1/', expires_in: 3600 },
      error: null,
      refetch: vi.fn<GrantRefetch>(),
    }),
  };
});
vi.mock('@/hooks/useShareLink', () => ({ useShareLink: () => ({ data: undefined }) }));
vi.mock('../FilePanelMemo', () => ({
  memoMimeForName: () => null,
  useAddToMemo: () => vi.fn<() => void>(),
  useWorkspaceMemoIndex: () => new Map(),
  useMemoStaleCheck: () => ({ status: null, sandboxText: null, refresh: () => {} }),
  MemoStaleBanner: () => null,
  MemoDiffModal: () => null,
}));
vi.mock('../SyntaxHighlighter', () => ({
  default: ({ children }: { children: string }) => <pre>{children}</pre>,
  oneDark: {},
  oneLight: {},
}));

vi.mock('@/pages/ChatAgent/utils/api/artifacts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/utils/api/artifacts')>();
  return {
    ...actual,
    findArtifact: vi.fn<typeof actual.findArtifact>(),
    ensureArtifact: vi.fn<typeof actual.ensureArtifact>(),
    getArtifactStatus: vi.fn<typeof actual.getArtifactStatus>(),
    listArtifactVersions: vi.fn<typeof actual.listArtifactVersions>(async () => []),
    unshareArtifact: vi.fn<typeof actual.unshareArtifact>(),
    setArtifactKeepUpdated: vi.fn<typeof actual.setArtifactKeepUpdated>(),
    setArtifactFileLeftOut: vi.fn<typeof actual.setArtifactFileLeftOut>(),
  };
});

vi.mock('@/api/user', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/user')>();
  return {
    ...actual,
    getCurrentUser: vi.fn<typeof actual.getCurrentUser>(),
  };
});

vi.mock('@/pages/Monitors/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/Monitors/api')>();
  return {
    ...actual,
    getMonitorByArtifact: vi.fn<typeof actual.getMonitorByArtifact>(async () => null),
    getSharedDocumentByArtifact: vi.fn<typeof actual.getSharedDocumentByArtifact>(async () => null),
    listCompanyMembers: vi.fn<typeof actual.listCompanyMembers>(async () => [
      { user_id: 'u-colleague-1', email: 'bob@company.com', name: 'Bob', tier: 'internal' },
    ]),
    publishMonitor: vi.fn<typeof actual.publishMonitor>(),
    shareDocument: vi.fn<typeof actual.shareDocument>(),
    switchShareMode: vi.fn<typeof actual.switchShareMode>(),
    updateMonitor: vi.fn<typeof actual.updateMonitor>(),
    updateSharedDocument: vi.fn<typeof actual.updateSharedDocument>(),
  };
});

import { getCurrentUser } from '@/api/user';
import { getWorkspace } from '@/pages/ChatAgent/utils/api';
import {
  ensureArtifact,
  findArtifact,
  getArtifactStatus,
  setArtifactFileLeftOut,
  unshareArtifact,
} from '@/pages/ChatAgent/utils/api/artifacts';
import { toast } from '@/components/ui/use-toast';
import {
  getMonitorByArtifact,
  getSharedDocumentByArtifact,
  publishMonitor,
  shareDocument,
  switchShareMode,
  updateMonitor,
  updateSharedDocument,
} from '@/pages/Monitors/api';
import FilePanel from '../FilePanel';
import { usePanelFiles } from '../chatView/usePanelFiles';
import { fileTarget } from '../filePanel/types';
import PublishDialog from '../PublishDialog';

const mockGetCurrentUser = vi.mocked(getCurrentUser);
const mockGetWorkspace = vi.mocked(getWorkspace);
const mockFind = vi.mocked(findArtifact);
const mockEnsure = vi.mocked(ensureArtifact);
const mockStatus = vi.mocked(getArtifactStatus);
const mockSetLeftOut = vi.mocked(setArtifactFileLeftOut);
const mockUnshare = vi.mocked(unshareArtifact);
const mockGetMonitor = vi.mocked(getMonitorByArtifact);
const mockGetSharedDoc = vi.mocked(getSharedDocumentByArtifact);
const mockPublishMonitor = vi.mocked(publishMonitor);
const mockShareDocument = vi.mocked(shareDocument);
const mockSwitchShareMode = vi.mocked(switchShareMode);

const ARTIFACT: Artifact = {
  kind: 'file' as const,
  artifact_id: '6f1c2a7e-3b4d-4e5f-8a9b-0c1d2e3f4a5b',
  code: 'k7f2m9q1x4z8',
  url: '/a/k7f2m9q1x4z8',
  workspace_id: 'ws-1',
  path: 'results/report.html',
  name: 'report.html',
  shared: false,
  shared_at: null,
  keep_updated: false,
  latest_seq: 0,
  bound_thread_id: null,
  open_comments: 0,
  unread: 0,
  created_at: '2026-11-16T00:00:00Z',
};

const STATUS: ArtifactStatus = {
  latest_seq: 0,
  live_sha256: 'a'.repeat(64),
  page_sha256: 'c'.repeat(64),
  files: [{ path: 'results/report.html', size: 1024, reason: 'entry', optional: false }],
  left_out: [],
  total_size: 1024,
  changed: null,
  drift: null,
};

describe('PublishDialog 4-tier monitor visibility (Checklist 8)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    runAuthResets();
    tierState.callerTier = 'internal';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    tierState.colleagueSharingEnabled = true;
    workspaceState.data = {
      status: 'running',
      name: 'ws-1',
      auto_publish_paused: false,
      auto_publish_pause_token: null,
    };
    workspaceState.requestedIds = [];
    mockGetCurrentUser.mockResolvedValue({
      user: {
        user_id: 'u-1',
        email: 'alice@company.com',
        name: 'Alice',
        policy: {
          models: { allowed: null },
          own_model_access: { api_keys: true, subscriptions: true },
          public_links: true,
          trading: true,
          own_machines: true,
          user_connectors: true,
          set_by: {},
        },
      },
    });
    mockGetWorkspace.mockImplementation(async () => ({
      workspace_id: 'ws-1',
      is_home: false,
      ...workspaceState.data,
    }));
    mockEnsure.mockResolvedValue(ARTIFACT);
    mockFind.mockResolvedValue(ARTIFACT);
    mockStatus.mockResolvedValue(STATUS);
    mockGetMonitor.mockResolvedValue(null);
    mockGetSharedDoc.mockResolvedValue(null);
    mockSwitchShareMode.mockReset();
    mockShareDocument.mockReset();
    mockPublishMonitor.mockResolvedValue({
      monitor: {
        monitor_id: 'm-1',
        slug: 'report',
        artifact_id: ARTIFACT.artifact_id,
        artifact_code: ARTIFACT.code,
        workspace_id: 'ws-1',
        entry_path: 'results/report.html',
        owner_user_id: 'u-1',
        owner_name: 'Alice',
        owner_email: 'alice@company.com',
        title: 'report',
        category: 'other',
        sort_order: 0,
        visibility: 'own',
        member_user_ids: [],
        published_seq: 1,
        keep_updated: false,
        source_kind: 'workspace',
        source_ref: 'ws-1:results/report.html',
        acl_revision: 1,
        last_publish_error: null,
        last_publish_failed_at: null,
        data_as_of: null,
        created_at: '2026-11-16T12:00:00Z',
        updated_at: '2026-11-16T12:00:00Z',
        can_manage: true,
      },
      versions: [],
      monitor_grant: 'm1.tok',
      frame_base: '/api/v1/dalton/monitors/g/m1.tok/',
      data_base: '/api/v1/dalton/monitors/g/m1.tok/data',
      expires_in: 43200,
      cut: true,
    });
  });

  it('sends the link state it was opened on', async () => {
    const record: Artifact = {
      ...ARTIFACT,
      revision: 3,
      audience: 'team',
      team_id: 't-1',
      team_name: 'Research',
      audiences: ['public', 'organization'],
      teams: [{ id: 't-1', name: 'Research' }],
    };
    mockFind.mockResolvedValue(record);
    mockEnsure.mockResolvedValue(record);
    mockPublishMonitor.mockRejectedValue(new Error('stop here'));
    const user = userEvent.setup();
    renderWithProviders(<PublishDialog open workspaceId="ws-1" path={record.path} onClose={() => {}} />);
    const asDashboard = await screen.findByRole('checkbox', { name: /Publish as dashboard/i });
    await user.click(asDashboard);
    const publish = await screen.findByRole('button', { name: 'Share' });
    await waitFor(() => expect(publish).toBeEnabled());
    expect(screen.queryAllByRole('radio')).toHaveLength(0);
    await user.click(publish);
    expect(mockPublishMonitor).toHaveBeenCalledWith(
      expect.objectContaining({ shown: { revision: 3, audience: 'team', team_id: 't-1' } }),
    );
  });

  it('external member only sees Only me visibility option', async () => {
    tierState.callerTier = 'external';
    renderWithProviders(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);

    await waitFor(() => expect(screen.getByRole('button', { name: 'Only me' })).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: 'Selected colleagues' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Company' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Anyone/i })).not.toBeInTheDocument();
  });

  it('internal member sees own, members, and company, but NOT public', async () => {
    tierState.callerTier = 'internal';
    renderWithProviders(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);

    await waitFor(() => expect(screen.getByRole('button', { name: 'Only me' })).toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'Selected colleagues' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Company' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Anyone/i })).not.toBeInTheDocument();

    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    // Selecting members opens company member multi-select
    await userEvent.click(screen.getByRole('button', { name: 'Selected colleagues' }));
    const bobBtn = await screen.findByRole('button', { name: /Bob/i });
    await userEvent.click(bobBtn);

    const publishBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({
      visibility: 'members',
      member_user_ids: ['u-colleague-1'],
    });
  });

  it('admin sees public tier and requires secondary confirmation before publishing publicly', async () => {
    tierState.callerTier = 'admin';
    renderWithProviders(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);

    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const publicBtn = await screen.findByRole('button', { name: /Anyone \(Public link\)/i });
    await userEvent.click(publicBtn);

    const publishBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    // Must not submit yet before confirmation
    expect(mockPublishMonitor).not.toHaveBeenCalled();

    const confirmBtn = await screen.findByRole('button', { name: 'Make public' });
    await userEvent.click(confirmBtn);

    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({
      visibility: 'public',
    });
  });

  it('external member opens PublishDialog from real FilePanel preview entry and publishes Only me monitor', async () => {
    tierState.callerTier = 'external';
    renderWithProviders(
      <FilePanel
        workspaceId="ws-1"
        callerTier="external"
        onClose={() => {}}
        files={['results/report.html']}
        target={fileTarget('results/report.html', {}, 1)}
        onTargetHandled={() => {}}
      />,
    );

    const headerPublishBtn = await screen.findByRole('button', { name: 'Share' });
    fireEvent.click(headerPublishBtn);

    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Only me' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Selected colleagues' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Company' })).not.toBeInTheDocument();

    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const submitBtns = screen.getAllByRole('button', { name: 'Share' });
    const dialogPublishBtn = submitBtns[submitBtns.length - 1];
    await waitFor(() => expect(dialogPublishBtn).toBeEnabled());
    await userEvent.click(dialogPublishBtn);

    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({
      workspace_id: 'ws-1',
      path: 'results/report.html',
      visibility: 'own',
      member_user_ids: [],
    });
  });

  it('non-admin opening an existing public monitor must explicitly reselect visibility before updating, keeps Unshare visible, and non-monitor shared file keeps Unshare button', async () => {
    tierState.callerTier = 'internal';
    mockGetMonitor.mockResolvedValue({
      monitor_id: 'm-pub',
      slug: 'pub-mon',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      owner_user_id: 'u-admin',
      owner_name: 'Admin',
      owner_email: 'admin@company.com',
      title: 'Public Monitor',
      category: 'overview',
      sort_order: 0,
      visibility: 'public',
      member_user_ids: [],
      published_seq: 1,
      keep_updated: false,
      source_kind: 'workspace',
      source_ref: 'ws-1:results/report.html',
      acl_revision: 1,
      last_publish_error: null,
      last_publish_failed_at: null,
      data_as_of: null,
      created_at: '2026-11-16T12:00:00Z',
      updated_at: '2026-11-16T12:00:00Z',
      can_manage: true,
    });

    const { unmount } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    expect(
      await screen.findByText('This link is currently public. Select who can view it before updating.'),
    ).toBeInTheDocument();
    const updateBtn = screen.getByRole('button', { name: 'Update' });
    expect(updateBtn).toBeDisabled();
    // Normal mode also exposes Unshare for an existing public monitor.
    expect(screen.getByRole('button', { name: 'Unshare' })).toBeEnabled();

    // Explicitly selecting Company re-enables Update and submits company visibility.
    await userEvent.click(screen.getByRole('button', { name: 'Company' }));
    await waitFor(() => expect(updateBtn).toBeEnabled());
    await userEvent.click(updateBtn);
    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({ visibility: 'company' });
    unmount();

    // Non-monitor shared legacy artifact keeps Unshare button
    mockGetMonitor.mockResolvedValue(null);
    mockEnsure.mockResolvedValue({
      ...ARTIFACT,
      shared: true,
      shared_at: '2026-11-16T12:00:00Z',
      latest_seq: 2,
    });
    mockFind.mockResolvedValue({
      ...ARTIFACT,
      shared: true,
      shared_at: '2026-11-16T12:00:00Z',
      latest_seq: 2,
    });
    mockUnshare.mockResolvedValue({ ...ARTIFACT, shared: false, latest_seq: 2 });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    const unshareBtn = await screen.findByRole('button', { name: 'Unshare' });
    await userEvent.click(unshareBtn);
    await waitFor(() => expect(mockUnshare).toHaveBeenCalledWith(ARTIFACT.artifact_id));
  });

  // DALTON-HOOK(colleague-access): verify auto-publish pause hint, confirm_pause_token submission, and server pause notice
  it('shows auto-publish paused hint, submits confirm_pause_token, and surfaces auto_publish_pause_notice', async () => {
    tierState.callerTier = 'internal';
    workspaceState.data = {
      status: 'running',
      name: 'ws-1',
      auto_publish_paused: true,
      auto_publish_pause_token: 'tok-pause-1',
    };

    const notice = '仍有进行中的同事协作轮次，结束后再确认';
    const publishedMonitor = {
      monitor_id: 'm-1',
      slug: 'report',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      title: 'report',
      category: 'other' as const,
      sort_order: 0,
      visibility: 'own' as const,
      member_user_ids: [],
      published_seq: 1,
      keep_updated: true,
      source_kind: 'workspace' as const,
      source_ref: 'ws-1:results/report.html',
      acl_revision: 1,
      last_publish_error: null,
      last_publish_failed_at: null,
      data_as_of: null,
      created_at: '2026-11-16T12:00:00Z',
      updated_at: '2026-11-16T12:00:00Z',
      can_manage: true,
    };
    mockPublishMonitor
      .mockImplementationOnce(async () => {
        workspaceState.data = {
          ...workspaceState.data,
          auto_publish_paused: true,
          auto_publish_pause_token: 'tok-pause-2',
        };
        mockGetMonitor.mockResolvedValue(publishedMonitor);
        return {
          monitor: publishedMonitor,
          versions: [],
          monitor_grant: 'm1.tok',
          frame_base: '/api/v1/dalton/monitors/g/m1.tok/',
          data_base: '/api/v1/dalton/monitors/g/m1.tok/data',
          expires_in: 43200,
          cut: true,
          auto_publish_paused: true,
          auto_publish_pause_token: 'tok-pause-2',
          auto_publish_pause_notice: notice,
        };
      })
      .mockImplementationOnce(async () => {
        workspaceState.data = {
          ...workspaceState.data,
          auto_publish_paused: false,
          auto_publish_pause_token: null,
        };
        return {
          monitor: publishedMonitor,
          versions: [],
          monitor_grant: 'm1.tok',
          frame_base: '/api/v1/dalton/monitors/g/m1.tok/',
          data_base: '/api/v1/dalton/monitors/g/m1.tok/data',
          expires_in: 43200,
          cut: true,
        };
      });

    renderWithProviders(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);

    expect(
      await screen.findByText(
        "Auto-update is paused because this workspace read a colleague's content. Review the files and visibility, then click Share to resume auto-update.",
      ),
    ).toBeInTheDocument();

    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const publishBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({
      workspace_id: 'ws-1',
      confirm_pause_token: 'tok-pause-1',
    });
    expect(await screen.findByText(notice)).toBeInTheDocument();
    expect(
      await screen.findByText(
        "Auto-update is paused because this workspace read a colleague's content. Review the files and visibility, then click Update to resume auto-update.",
      ),
    ).toBeInTheDocument();

    // Next publish carries the refreshed token returned by the server and clears the pause hint when resumed
    const updateBtn = await screen.findByRole('button', { name: 'Update' });
    await waitFor(() => expect(updateBtn).toBeEnabled());
    await userEvent.click(updateBtn);

    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(2));
    expect(mockPublishMonitor.mock.calls[1][0]).toMatchObject({
      confirm_pause_token: 'tok-pause-2',
    });
    await waitFor(() => {
      expect(screen.queryByText(notice)).not.toBeInTheDocument();
      expect(
        screen.queryByText(
          "Auto-update is paused because this workspace read a colleague's content. Review the files and visibility, then click Update to resume auto-update.",
        ),
      ).not.toBeInTheDocument();
    });
  });

  // DALTON-HOOK(colleague-access): when colleague sharing switch is OFF, skip workspace refetch & invalidation
  it('skips workspace detail fetch, refetch, and workspace query invalidations when colleague sharing is off', async () => {
    tierState.callerTier = 'internal';
    tierState.colleagueSharingEnabled = false;
    workspaceState.data = {
      status: 'running',
      name: 'ws-1',
      auto_publish_paused: true,
      auto_publish_pause_token: 'tok-stale',
    };

    const { queryClient } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const publishBtn = await screen.findByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());

    expect(workspaceState.requestedIds.every((id) => id === null)).toBe(true);
    expect(mockGetWorkspace).not.toHaveBeenCalled();
    expect(
      screen.queryByText(/Auto-update is paused because this workspace read a colleague's content/),
    ).not.toBeInTheDocument();

    await userEvent.click(publishBtn);
    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).not.toHaveProperty('confirm_pause_token');

    const invalidatedRoots = invalidateSpy.mock.calls.map((c) => {
      const arg = c[0] as { queryKey?: unknown[] } | undefined;
      return arg?.queryKey?.[0];
    });
    expect(invalidatedRoots).not.toContain('workspaces');
  });

  // DALTON-HOOK(colleague-access): refreshed workspace detail updates pause state while notice persists until next submit
  it('prefers freshly refetched workspace detail for pause state while keeping the publish notice until the next submit', async () => {
    tierState.callerTier = 'internal';
    tierState.colleagueSharingEnabled = true;
    workspaceState.data = {
      status: 'running',
      name: 'ws-1',
      auto_publish_paused: true,
      auto_publish_pause_token: 'tok-1',
    };

    const publishedMonitor = {
      monitor_id: 'm-1',
      slug: 'report',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      title: 'report',
      category: 'other' as const,
      sort_order: 0,
      visibility: 'own' as const,
      member_user_ids: [],
      published_seq: 1,
      keep_updated: true,
      source_kind: 'workspace' as const,
      source_ref: 'ws-1:results/report.html',
      acl_revision: 1,
      last_publish_error: null,
      last_publish_failed_at: null,
      data_as_of: null,
      created_at: '2026-11-16T12:00:00Z',
      updated_at: '2026-11-16T12:00:00Z',
      can_manage: true,
    };
    mockPublishMonitor.mockImplementationOnce(async () => {
      workspaceState.data = {
        ...workspaceState.data,
        auto_publish_paused: true,
        auto_publish_pause_token: 'tok-2',
      };
      mockGetMonitor.mockResolvedValue(publishedMonitor);
      return {
        monitor: publishedMonitor,
        versions: [],
        monitor_grant: 'm1.tok',
        frame_base: '/api/v1/dalton/monitors/g/m1.tok/',
        data_base: '/api/v1/dalton/monitors/g/m1.tok/data',
        expires_in: 43200,
        cut: true,
        auto_publish_paused: true,
        auto_publish_pause_token: 'tok-2',
        auto_publish_pause_notice: '仍有进行中的同事协作轮次，结束后再确认',
      };
    });

    const { queryClient } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    expect(
      await screen.findByText(/Auto-update is paused because this workspace read a colleague's content/),
    ).toBeInTheDocument();
    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const publishBtn = await screen.findByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);
    expect(await screen.findByText('仍有进行中的同事协作轮次，结束后再确认')).toBeInTheDocument();

    // Another tab clears the pause and this dialog receives a fresher workspace detail
    workspaceState.data = {
      status: 'running',
      name: 'ws-1',
      auto_publish_paused: false,
      auto_publish_pause_token: null,
    };
    act(() => {
      queryClient.setQueryData<Workspace>(queryKeys.workspaces.detail('ws-1'), {
        workspace_id: 'ws-1',
        is_home: false,
        ...workspaceState.data,
      });
    });

    await waitFor(() => {
      expect(
        screen.queryByText(/Auto-update is paused because this workspace read a colleague's content/),
      ).not.toBeInTheDocument();
    });
    expect(screen.getByText('仍有进行中的同事协作轮次，结束后再确认')).toBeInTheDocument();

    const updateBtn = await screen.findByRole('button', { name: 'Update' });
    await waitFor(() => expect(updateBtn).toBeEnabled());
    await userEvent.click(updateBtn);
    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(2));
    expect(mockPublishMonitor.mock.calls[1][0]).not.toHaveProperty('confirm_pause_token');
    await waitFor(() => {
      expect(screen.queryByText('仍有进行中的同事协作轮次，结束后再确认')).not.toBeInTheDocument();
    });
  });

  it('renders 2x2 visibility grid and inline file reason on mobile while keeping desktop SegmentedControl', async () => {
    const originalMatchMedia = window.matchMedia;
    const prevTier = tierState.callerTier;
    tierState.callerTier = 'admin';
    mockStatus.mockResolvedValue({
      ...STATUS,
      left_out: [{ path: 'results/notes.md', size: 128, reason: 'markdown', optional: true }],
    });
    const setMedia = (mobile: boolean) => {
      tierState.isMobile = mobile;
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        configurable: true,
        value: vi.fn().mockImplementation((query: string) => ({
          matches:
            query === '(max-width: 767px)' || query === '(pointer: coarse)' ? mobile : false,
          media: query,
          onchange: null,
          addListener: vi.fn(),
          removeListener: vi.fn(),
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
          dispatchEvent: vi.fn(),
        })),
      });
    };

    try {
      setMedia(true);
      const { unmount } = renderWithProviders(
        <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
      );
      const grid = await screen.findByTestId('publish-visibility-grid');
      expect(grid.className).toContain('grid-cols-2');
      await waitFor(() => {
        expect(grid.querySelectorAll('button')).toHaveLength(4);
      });
      const inlineReasons = await screen.findAllByTestId('publish-file-inline-reason');
      expect(inlineReasons.length).toBeGreaterThan(0);
      unmount();

      setMedia(false);
      renderWithProviders(
        <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
      );
      await screen.findByRole('button', { name: 'Share' });
      expect(screen.queryByTestId('publish-visibility-grid')).toBeNull();
      expect(screen.queryByTestId('publish-file-inline-reason')).toBeNull();
    } finally {
      tierState.callerTier = prevTier;
      tierState.isMobile = false;
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        configurable: true,
        value: originalMatchMedia,
      });
    }
  });

  it('clears public selection on live admin -> internal downgrade without rebounding to existing public monitor', async () => {
    tierState.callerTier = 'admin';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    vi.mocked(getMonitorByArtifact).mockResolvedValue({
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);

    const { rerender } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const updateBtn = await screen.findByRole('button', { name: 'Update' });
    await waitFor(() => expect(updateBtn).toBeEnabled());

    // Live downgrade admin -> internal while dialog is open.
    tierState.callerTier = 'internal';
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Update' })).toBeDisabled();
    });
    expect(screen.queryByRole('button', { name: /Public|公开/i })).toBeNull();
    // Selecting company explicitly re-enables Update.
    await userEvent.click(screen.getByRole('button', { name: /Company|全公司/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Update' })).toBeEnabled());
  });

  it('blocks external owner republish on non-own monitor and offers standalone downgrade-to-own action', async () => {
    tierState.callerTier = 'external';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    vi.mocked(getMonitorByArtifact).mockResolvedValue({
      monitor_id: 'mon-co',
      slug: 'co-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Company Monitor',
      category: 'other',
      visibility: 'company',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);
    vi.mocked(updateMonitor).mockResolvedValue({
      monitor: {
        monitor_id: 'mon-co',
        slug: 'co-slug',
        artifact_id: ARTIFACT.artifact_id,
        workspace_id: 'ws-1',
        title: 'Company Monitor',
        category: 'other',
        visibility: 'own',
        published_seq: 1,
        keep_updated: false,
        member_user_ids: [],
      },
    } as never);

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const downgradeBtn = await screen.findByRole('button', { name: /Change to Only me|改为仅自己可见/i });
    expect(screen.getByRole('button', { name: 'Update' })).toBeDisabled();
    // External caller never sees copy link button or footer monitor link.
    expect(screen.queryByRole('button', { name: /^Copy$/i })).toBeNull();
    expect(screen.queryByRole('link')).toBeNull();

    await userEvent.click(downgradeBtn);
    await waitFor(() =>
      expect(updateMonitor).toHaveBeenCalledWith('co-slug', { visibility: 'own', member_user_ids: [] }),
    );
    expect(publishMonitor).not.toHaveBeenCalled();
  });

  it('unshareOnly uniquely calls POST /artifacts/{id}/unshare, invalidates 3 cache groups, hides link/copy, and stays clickable while confirming', async () => {
    tierState.callerTier = 'unknown';
    tierState.status = 'loading';
    tierState.isConfirming = true;
    vi.mocked(getMonitorByArtifact).mockResolvedValue({
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Admin Taken Over Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);
    vi.mocked(unshareArtifact).mockResolvedValue({
      ...ARTIFACT,
      shared: false,
      latest_seq: 1,
    });

    const { queryClient } = renderWithProviders(
      <PublishDialog open unshareOnly workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    const unshareBtn = await screen.findByRole('button', { name: /Unshare|停止分享/i });
    expect(unshareBtn).toBeEnabled();
    expect(screen.queryByRole('button', { name: /^Copy$/i })).toBeNull();
    expect(screen.queryByRole('link')).toBeNull();

    await userEvent.click(unshareBtn);
    await waitFor(() => expect(unshareArtifact).toHaveBeenCalledWith(ARTIFACT.artifact_id));
    expect(unshareArtifact).toHaveBeenCalledTimes(1);
    const keys = invalidateSpy.mock.calls.map((c) => c[0]?.queryKey);
    expect(keys).toContainEqual(queryKeys.daltonMonitors.all);
    expect(keys).toContainEqual(queryKeys.artifacts.pathsIn('ws-1'));
    expect(keys).toContainEqual(queryKeys.shareLinks.byWorkspace('ws-1'));
  });

  it('displays formatted 403 detail and triggers revalidate() on publish 403', async () => {
    tierState.callerTier = 'internal';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    tierState.revalidate.mockClear();
    vi.mocked(toast).mockClear();
    vi.mocked(publishMonitor).mockRejectedValueOnce(
      new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
        status: 403,
        statusText: 'Forbidden',
        headers: {},
        data: {
          detail: { code: 'external_member_forbidden', message: '外部成员无法发布公司监控' },
        },
      }),
    );

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    await userEvent.click(await screen.findByRole('checkbox', { name: /Publish as dashboard/i }));
    const publishBtn = await screen.findByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    await waitFor(() => expect(tierState.revalidate).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({
        description: '外部成员无法发布公司监控',
        variant: 'destructive',
      }),
    );
  });

  it('fails closed when existing monitor query is pending or errors so external members cannot publish over an unknown monitor', async () => {
    tierState.callerTier = 'external';
    tierState.status = 'ready';
    tierState.isConfirming = false;

    let rejectMonitor!: (err: Error) => void;
    mockGetMonitor
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            rejectMonitor = reject;
          }),
      )
      .mockResolvedValueOnce(null);

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    // While existingMonitorQuery is pending, Share stays disabled.
    const publishBtn = await screen.findByRole('button', { name: 'Share' });
    await waitFor(() => expect(mockGetMonitor).toHaveBeenCalledTimes(1));
    expect(publishBtn).toBeDisabled();

    // When existingMonitorQuery errors, Share stays disabled and a retryable error banner shows.
    act(() => {
      rejectMonitor(new Error('monitor lookup failed'));
    });
    expect(await screen.findByText('Failed to load monitors')).toBeInTheDocument();
    expect(publishBtn).toBeDisabled();

    // Retrying and resolving null re-enables Share.
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(publishBtn).toBeEnabled());
  });

  it('hides keep_updated for external members, forces keep_updated=false on publish, and blocks stale toggleKeep closures', async () => {
    tierState.callerTier = 'external';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    mockEnsure.mockResolvedValue({ ...ARTIFACT, keep_updated: true });
    mockGetMonitor.mockResolvedValue({
      monitor_id: 'mon-own',
      slug: 'own-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Own Monitor',
      category: 'other',
      visibility: 'own',
      published_seq: 1,
      keep_updated: true,
      member_user_ids: [],
    } as never);

    const { unmount } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const updateBtn = await screen.findByRole('button', { name: 'Update' });
    await waitFor(() => expect(updateBtn).toBeEnabled());
    expect(screen.queryByRole('switch', { name: 'Auto-update when files change' })).toBeNull();

    await userEvent.click(updateBtn);
    await waitFor(() => expect(mockPublishMonitor).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor.mock.calls[0][0]).toMatchObject({
      visibility: 'own',
      keep_updated: false,
    });
    unmount();

    // Stale internal closure downgraded to external synchronously before click cannot toggle keep_updated.
    tierState.callerTier = 'internal';
    vi.mocked(updateMonitor).mockClear();
    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    const keepSwitch = await screen.findByRole('switch', { name: 'Auto-update when files change' });
    await waitFor(() => expect(keepSwitch).toBeEnabled());

    tierState.callerTier = 'external';
    fireEvent.click(keepSwitch);
    expect(updateMonitor).not.toHaveBeenCalled();
  });

  it('hides selectable link box during isConfirming, keeps normal-mode Unshare clickable, and prevents footer monitor link click on stale identity', async () => {
    tierState.callerTier = 'internal';
    tierState.status = 'ready';
    tierState.isConfirming = true;
    mockGetMonitor.mockResolvedValue({
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);
    mockUnshare.mockResolvedValue({ ...ARTIFACT, shared: false, latest_seq: 1 });

    const { rerender } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const unshareBtn = await screen.findByRole('button', { name: 'Unshare' });
    expect(unshareBtn).toBeEnabled();
    expect(screen.queryByRole('button', { name: /^Copy$/i })).toBeNull();
    expect(screen.queryByText(/\/m\/pub-slug/)).toBeNull();
    expect(screen.queryByRole('link')).toBeNull();

    await userEvent.click(unshareBtn);
    await waitFor(() => expect(mockUnshare).toHaveBeenCalledWith(ARTIFACT.artifact_id));

    // When settled, footer link renders; if identity flips to confirming before click, click is prevented.
    tierState.isConfirming = false;
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    const footerLink = await screen.findByRole('link', { name: /Open in new window/i });
    tierState.isConfirming = true;
    const clickEvent = new MouseEvent('click', { bubbles: true, cancelable: true });
    footerLink.dispatchEvent(clickEvent);
    expect(clickEvent.defaultPrevented).toBe(true);
  });

  it('FilePanel treats isConfirming with status=ready as unknown tier, hiding owner publish while keeping stop-share for public monitors', async () => {
    tierState.callerTier = 'admin';
    tierState.status = 'ready';
    tierState.isConfirming = true;
    mockFind.mockResolvedValue({ ...ARTIFACT, shared: false });
    mockGetMonitor.mockResolvedValue({
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);

    renderWithProviders(
      <FilePanel
        workspaceId="ws-1"
        onClose={() => {}}
        files={['results/report.html']}
        target={fileTarget('results/report.html', {}, 1)}
        onTargetHandled={() => {}}
      />,
    );

    const stopBtn = await screen.findByRole('button', { name: /Stop sharing|Unshare/i });
    expect(stopBtn).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
  });

  it('usePanelFiles -> FilePanel production callerTier path drops owner comment/pin/publish on the same tick isConfirming flips true, while keeping stop-share for public monitors and shared files', async () => {
    tierState.callerTier = 'admin';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    mockFind.mockResolvedValue({ ...ARTIFACT, shared: false });
    mockGetMonitor.mockResolvedValue({
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: ARTIFACT.artifact_id,
      workspace_id: 'ws-1',
      title: 'Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as never);

    function PanelHarness({ filePath }: { filePath: string }) {
      const { panelAccess } = usePanelFiles({
        isHome: false,
        workspaceId: 'ws-1',
        includeSystem: false,
      });
      return (
        <FilePanel
          workspaceId="ws-1"
          onClose={() => {}}
          files={[filePath]}
          target={fileTarget(filePath, {}, 1)}
          onTargetHandled={() => {}}
          {...panelAccess}
        />
      );
    }

    const { rerender, unmount } = renderWithProviders(
      <PanelHarness filePath="results/report.html" />,
    );

    // Ready admin sees owner controls: Share, Comment, and Pin to dashboard.
    expect(await screen.findByRole('button', { name: 'Share' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Comment' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Set as dashboard' })).toBeInTheDocument();

    // Same-tick revalidation: status stays 'ready' with cached 'admin', isConfirming flips true.
    tierState.isConfirming = true;
    rerender(<PanelHarness filePath="results/report.html" />);

    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Comment' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Set as dashboard' })).toBeNull();
    expect(await screen.findByRole('button', { name: /Stop sharing|Unshare/i })).toBeInTheDocument();
    unmount();

    // Also verify existing public shared file (without public monitor) retains stop-share during isConfirming.
    tierState.isConfirming = true;
    mockFind.mockResolvedValue({ ...ARTIFACT, shared: true });
    mockGetMonitor.mockResolvedValue(null);

    renderWithProviders(<PanelHarness filePath="results/report.html" />);
    expect(await screen.findByRole('button', { name: /Stop sharing|Unshare/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Comment' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Set as dashboard' })).toBeNull();
  });

  it('disables file inclusion checkboxes during identity revalidation and for external members, and triggers revalidate with formatted 403 toast on left-out 403', async () => {
    tierState.callerTier = 'internal';
    tierState.status = 'ready';
    tierState.isConfirming = false;
    mockStatus.mockResolvedValue({
      ...STATUS,
      files: [
        ...STATUS.files,
        { path: 'results/notes.md', size: 128, reason: 'markdown', optional: true },
      ],
    });
    mockSetLeftOut.mockReset();

    const { rerender } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const checkbox = await screen.findByRole('checkbox', { name: /notes\.md/i });
    expect(checkbox).toBeEnabled();

    // Revalidation starts: checkbox disables and clicking does not issue POST /left-out.
    tierState.isConfirming = true;
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    expect(screen.getByRole('checkbox', { name: /notes\.md/i })).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: /notes\.md/i }));
    expect(mockSetLeftOut).not.toHaveBeenCalled();

    // External owner: checkbox stays disabled and cannot issue POST /left-out.
    tierState.isConfirming = false;
    tierState.callerTier = 'external';
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    expect(screen.getByRole('checkbox', { name: /notes\.md/i })).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: /notes\.md/i }));
    expect(mockSetLeftOut).not.toHaveBeenCalled();

    // Internal owner encounters a 403 race on POST /left-out -> revalidates identity and shows server detail.
    tierState.callerTier = 'internal';
    tierState.revalidate.mockClear();
    vi.mocked(toast).mockClear();
    mockSetLeftOut.mockRejectedValueOnce(
      new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
        status: 403,
        statusText: 'Forbidden',
        headers: {},
        data: { detail: { code: 'external_member_forbidden', message: '外部成员无法修改发布文件列表' } },
      }),
    );
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    const enabledBox = screen.getByRole('checkbox', { name: /notes\.md/i });
    expect(enabledBox).toBeEnabled();
    fireEvent.click(enabledBox);

    await waitFor(() => expect(mockSetLeftOut).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(tierState.revalidate).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith({
      description: '外部成员无法修改发布文件列表',
      variant: 'destructive',
    });
  });

  it('disables public confirmation button without closing dialog and disables member selection list while identity is confirming', async () => {
    tierState.callerTier = 'admin';
    tierState.status = 'ready';
    tierState.isConfirming = false;

    const { rerender } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    // 1. Switch to "members" visibility and verify member button disables during revalidation.
    const membersOption = await screen.findByRole('button', { name: /Selected colleagues|指定同事/i });
    await userEvent.click(membersOption);
    const bobBtn = await screen.findByRole('button', { name: /Bob/i });
    expect(bobBtn).toBeEnabled();
    expect(bobBtn).toHaveAttribute('aria-pressed', 'false');

    tierState.isConfirming = true;
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    expect(screen.getByRole('button', { name: /Bob/i })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /Bob/i }));
    expect(screen.getByRole('button', { name: /Bob/i })).toHaveAttribute('aria-pressed', 'false');

    // 2. Switch to "public" when settled, open ConfirmDialog, then start revalidation.
    tierState.isConfirming = false;
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    await userEvent.click(screen.getByRole('button', { name: /Public|公开/i }));
    const publishBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    const confirmBtn = await screen.findByRole('button', { name: /Make public|确认公开/i });
    expect(confirmBtn).toBeEnabled();

    tierState.isConfirming = true;
    rerender(<PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />);
    const disabledConfirmBtn = screen.getByRole('button', { name: /Make public|确认公开/i });
    expect(disabledConfirmBtn).toBeDisabled();
    fireEvent.click(disabledConfirmBtn);
    expect(mockPublishMonitor).not.toHaveBeenCalled();
    // Dialog remains open rather than dismissing on a blocked confirm click.
    expect(screen.getByRole('button', { name: /Make public|确认公开/i })).toBeInTheDocument();
  });

  it('updates bottom status copy across all 4 visibility levels and shares md files via shareDocument instead of publishMonitor', async () => {
    tierState.callerTier = 'admin';
    const mdArtifact: Artifact = {
      ...ARTIFACT,
      path: 'notes/memo.md',
      name: 'memo.md',
    };
    mockEnsure.mockResolvedValue(mdArtifact);
    mockFind.mockResolvedValue(mdArtifact);
    mockStatus.mockResolvedValue({
      ...STATUS,
      files: [{ path: 'notes/memo.md', size: 256, reason: 'entry', optional: false }],
      total_size: 256,
    });
    const savedDoc = {
      doc_id: 'd-md-1',
      artifact_id: mdArtifact.artifact_id,
      artifact_code: mdArtifact.code,
      workspace_id: 'ws-1',
      entry_path: 'notes/memo.md',
      file_name: 'memo.md',
      title: 'memo.md',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'members' as const,
      member_user_ids: ['u-colleague-1'],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 1,
      url: `/a/${mdArtifact.code}`,
      created_at: '2026-11-27T08:00:00Z',
      updated_at: '2026-11-27T08:00:00Z',
      can_manage: true,
    };
    mockShareDocument.mockImplementation(async () => {
      mockGetSharedDoc.mockResolvedValue(savedDoc);
      return { document: savedDoc, cut: true };
    });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="notes/memo.md" onClose={() => {}} />,
    );

    // Monitor-only title & category inputs and dashboard checkbox are hidden for non-HTML files
    expect(await screen.findByText('Only you can open this link.')).toBeInTheDocument();
    expect(screen.queryByPlaceholderText('Enter dashboard title')).toBeNull();
    expect(screen.queryByRole('checkbox', { name: /Publish as dashboard/i })).toBeNull();
    expect(screen.queryByTestId('publish-status-pending')).toBeNull();

    // Switching to Selected colleagues before saving keeps active Private status and shows "After saving:" preview
    await userEvent.click(screen.getByRole('button', { name: 'Selected colleagues' }));
    expect(screen.getByText('Private')).toBeInTheDocument();
    expect(screen.getByText('Only you can open this link.')).toBeInTheDocument();
    expect(screen.getByTestId('publish-status-pending')).toHaveTextContent(
      'After saving: Colleagues you select can open this link.',
    );

    // Switching to Company previews team copy while active status stays Private
    await userEvent.click(screen.getByRole('button', { name: 'Company' }));
    expect(screen.getByText('Private')).toBeInTheDocument();
    expect(screen.getByTestId('publish-status-pending')).toHaveTextContent(
      'After saving: Team members can open this link.',
    );

    // Switching to Anyone (Public link) previews public copy while active status stays Private
    await userEvent.click(screen.getByRole('button', { name: /Anyone \(Public link\)/i }));
    expect(screen.getByText('Private')).toBeInTheDocument();
    expect(screen.getByTestId('publish-status-pending')).toHaveTextContent(
      'After saving: Anyone with the link can open it.',
    );

    // Share md to Selected colleagues -> calls shareDocument, NEVER publishMonitor
    await userEvent.click(screen.getByRole('button', { name: 'Selected colleagues' }));
    const bobBtn = await screen.findByRole('button', { name: /Bob/i });
    await userEvent.click(bobBtn);
    const publishBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    await userEvent.click(publishBtn);

    await waitFor(() => expect(mockShareDocument).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor).not.toHaveBeenCalled();
    expect(mockShareDocument.mock.calls[0][0]).toMatchObject({
      workspace_id: 'ws-1',
      path: 'notes/memo.md',
      visibility: 'members',
      member_user_ids: ['u-colleague-1'],
    });

    // Once saved as Selected colleagues, switching back to Only me keeps active status and shows pending hint
    expect(await screen.findByText('Colleagues you select can open this link.')).toBeInTheDocument();
    expect(screen.queryByTestId('publish-status-pending')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Only me' }));
    expect(screen.getByText('Colleagues you select can open this link.')).toBeInTheDocument();
    expect(screen.getByTestId('publish-status-pending')).toHaveTextContent(
      'After saving: Only you can open this link.',
    );
  });

  it('hides public link option for admin when /users/me fails or omits policy', async () => {
    tierState.callerTier = 'admin';

    // 1. /users/me fails -> wait for query error state, public option stays hidden
    mockGetCurrentUser.mockRejectedValue(new Error('Account service unavailable'));
    const errorQc = createTestQueryClient();
    const errorView = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
      { queryClient: errorQc },
    );

    expect(await screen.findByRole('button', { name: 'Company' })).toBeInTheDocument();
    await waitFor(() => {
      expect(errorQc.getQueryState(queryKeys.user.me())?.status).toBe('error');
    });
    expect(screen.queryByRole('button', { name: /Anyone \(Public link\)/i })).toBeNull();
    errorView.unmount();

    // 2. /users/me succeeds without policy -> public option stays hidden
    mockGetCurrentUser.mockResolvedValue({
      user: {
        user_id: 'u-1',
        email: 'alice@company.com',
        name: 'Alice',
      },
    });
    const noPolicyQc = createTestQueryClient();
    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
      { queryClient: noPolicyQc },
    );

    expect(await screen.findByRole('button', { name: 'Company' })).toBeInTheDocument();
    await waitFor(() => {
      expect(noPolicyQc.getQueryState(queryKeys.user.me())?.status).toBe('success');
    });
    expect(screen.queryByRole('button', { name: /Anyone \(Public link\)/i })).toBeNull();
  });

  it('defaults HTML first share to regular share (unchecked), submits shareDocument, and switches to publishMonitor when checked', async () => {
    tierState.callerTier = 'internal';
    const htmlDoc = {
      doc_id: 'd-html-1',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'report',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 1,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    mockShareDocument.mockResolvedValue({ document: htmlDoc, cut: true });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const checkbox = await screen.findByRole('checkbox', { name: /Publish as dashboard/i });
    expect(checkbox).not.toBeChecked();
    expect(screen.queryByPlaceholderText('Enter dashboard title')).toBeNull();
    await waitFor(() => {
      expect(mockGetMonitor).toHaveBeenCalledWith(ARTIFACT.artifact_id);
      expect(mockGetSharedDoc).toHaveBeenCalledWith(ARTIFACT.artifact_id);
    });

    await userEvent.click(screen.getByRole('button', { name: 'Company' }));
    const shareBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(shareBtn).toBeEnabled());
    await userEvent.click(shareBtn);

    await waitFor(() => expect(mockShareDocument).toHaveBeenCalledTimes(1));
    expect(mockPublishMonitor).not.toHaveBeenCalled();
    expect(mockShareDocument.mock.calls[0][0]).toMatchObject({
      workspace_id: 'ws-1',
      path: 'results/report.html',
      visibility: 'company',
    });
  });

  it('switches an existing dashboard HTML to regular share (collapses fields, restores on revert, updates caches and link)', async () => {
    tierState.callerTier = 'internal';
    const existingMon = {
      monitor_id: 'm-existing',
      slug: 'existing-dash',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      title: 'Existing Dash',
      category: 'overview' as const,
      sort_order: 0,
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 2,
      keep_updated: true,
      source_kind: 'workspace' as const,
      source_ref: 'ws-1:results/report.html',
      acl_revision: 1,
      last_publish_error: null,
      last_publish_failed_at: null,
      data_as_of: null,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    const switchedDoc = {
      doc_id: 'd-switched',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'Existing Dash',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 2,
      keep_updated: true,
      acl_revision: 2,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    mockGetMonitor.mockResolvedValue(existingMon);
    mockGetSharedDoc.mockResolvedValue(null);
    mockSwitchShareMode.mockImplementation(async () => {
      mockGetSharedDoc.mockResolvedValue(switchedDoc);
      mockGetMonitor.mockResolvedValue(null);
      return {
        mode: 'document',
        switched: true,
        document: switchedDoc,
        url: switchedDoc.url,
      };
    });

    const { queryClient } = renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    const checkbox = await screen.findByRole('checkbox', { name: /Publish as dashboard/i });
    await waitFor(() => expect(checkbox).toBeChecked());
    expect(await screen.findByDisplayValue('Existing Dash')).toBeInTheDocument();

    // Unchecking collapses other fields, shows hint, changes button to Switch to regular share
    await userEvent.click(checkbox);
    expect(screen.getByText('Only changes how it opens. Content and visibility stay the same.')).toBeInTheDocument();
    expect(screen.queryByDisplayValue('Existing Dash')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Company' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Switch to regular share' })).toBeEnabled();

    // Checking back restores normal dialog without calling switchShareMode
    await userEvent.click(checkbox);
    expect(mockSwitchShareMode).not.toHaveBeenCalled();
    expect(screen.getByDisplayValue('Existing Dash')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Update' })).toBeInTheDocument();

    // Unchecking again and submitting calls switchShareMode only
    await userEvent.click(checkbox);
    await userEvent.click(screen.getByRole('button', { name: 'Switch to regular share' }));

    await waitFor(() => expect(mockSwitchShareMode).toHaveBeenCalledTimes(1));
    expect(mockSwitchShareMode).toHaveBeenCalledWith({
      artifact_id: ARTIFACT.artifact_id,
      as_monitor: false,
    });
    expect(mockPublishMonitor).not.toHaveBeenCalled();
    expect(mockShareDocument).not.toHaveBeenCalled();

    // Stays in dialog showing the new state and new /a/<code> link
    await waitFor(() => {
      expect(screen.getByRole('checkbox', { name: /Publish as dashboard/i })).not.toBeChecked();
    });
    expect(screen.getByText(`${window.location.origin}/a/${ARTIFACT.code}`)).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.daltonMonitors.all });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.artifacts.pathsIn('ws-1') });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.share.metadataOf(ARTIFACT.code) });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.daltonMonitors.detail('existing-dash') });
  });

  it('prefers document row over monitor row for HTML and switches regular share back to dashboard', async () => {
    tierState.callerTier = 'internal';
    const docRow = {
      doc_id: 'd-active',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'My HTML',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 3,
      keep_updated: false,
      acl_revision: 4,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    const staleMon = {
      monitor_id: 'm-stale',
      slug: 'my-html',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      title: 'My HTML',
      category: 'stocks' as const,
      sort_order: 0,
      visibility: 'own' as const,
      member_user_ids: [],
      published_seq: 3,
      keep_updated: false,
      source_kind: 'workspace' as const,
      source_ref: 'ws-1:results/report.html',
      acl_revision: 3,
      last_publish_error: null,
      last_publish_failed_at: null,
      data_as_of: null,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    const restoredMon = { ...staleMon, visibility: 'company' as const, acl_revision: 5 };
    mockGetSharedDoc.mockResolvedValue(docRow);
    mockGetMonitor.mockResolvedValue(staleMon);
    mockSwitchShareMode.mockImplementation(async () => {
      mockGetSharedDoc.mockResolvedValue(null);
      mockGetMonitor.mockResolvedValue(restoredMon);
      return {
        mode: 'monitor',
        switched: true,
        monitor: restoredMon,
        url: '/monitors/my-html',
      };
    });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const checkbox = await screen.findByRole('checkbox', { name: /Publish as dashboard/i });
    expect(checkbox).not.toBeChecked();
    expect(await screen.findByText(`${window.location.origin}/a/${ARTIFACT.code}`)).toBeInTheDocument();

    await userEvent.click(checkbox);
    expect(screen.getByText('Only changes how it opens. Content and visibility stay the same.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Switch to dashboard' }));

    await waitFor(() => expect(mockSwitchShareMode).toHaveBeenCalledTimes(1));
    expect(mockSwitchShareMode).toHaveBeenCalledWith({
      artifact_id: ARTIFACT.artifact_id,
      as_monitor: true,
    });
    await waitFor(() => {
      expect(screen.getByRole('checkbox', { name: /Publish as dashboard/i })).toBeChecked();
    });
    expect(screen.getByText(/\/monitors\/my-html/)).toBeInTheDocument();
  });

  it('clears drafts on stop sharing and holds submit until both queries refresh', async () => {
    tierState.callerTier = 'internal';
    const docRow = {
      doc_id: 'd-stop',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'Shared HTML',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'members' as const,
      member_user_ids: ['u-colleague-1'],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 1,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    const stoppedDoc = { ...docRow, visibility: 'own' as const, member_user_ids: [], acl_revision: 2 };
    let resolveDocRefresh!: (value: typeof stoppedDoc) => void;
    mockGetSharedDoc
      .mockResolvedValueOnce(docRow)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveDocRefresh = resolve;
          }),
      );
    mockGetMonitor.mockResolvedValue(null);
    mockUnshare.mockResolvedValue({ ...ARTIFACT, shared: false, latest_seq: 1 });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const unshareBtn = await screen.findByRole('button', { name: 'Unshare' });
    await userEvent.click(unshareBtn);

    await waitFor(() => expect(mockUnshare).toHaveBeenCalledWith(ARTIFACT.artifact_id));
    // While post-stop refresh is still in flight, submit stays disabled
    const updateBtn = screen.getByRole('button', { name: 'Update' });
    expect(updateBtn).toBeDisabled();
    // so does the scope, whose member list still shows the old names
    expect(screen.getByRole('button', { name: 'Only me' })).toBeDisabled();

    // Once refreshed to own with empty members, stale member list is gone
    act(() => {
      resolveDocRefresh(stoppedDoc);
    });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Only me' })).toHaveAttribute('aria-pressed', 'true'));
  });

  it('blocks mode switching and submit while auto-update request is pending, and reverts toggle on error', async () => {
    tierState.callerTier = 'internal';
    const docRow = {
      doc_id: 'd-keep',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'Keep HTML',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 1,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    mockGetSharedDoc.mockResolvedValue(docRow);
    mockGetMonitor.mockResolvedValue(null);
    let rejectKeep!: (err: Error) => void;
    vi.mocked(updateSharedDocument).mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectKeep = reject;
        }),
    );

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const keepSwitch = await screen.findByRole('switch', { name: 'Auto-update when files change' });
    const updateBtn = await screen.findByRole('button', { name: 'Update' });
    const checkbox = screen.getByRole('checkbox', { name: /Publish as dashboard/i });
    await waitFor(() => expect(keepSwitch).toBeEnabled());

    await userEvent.click(keepSwitch);
    expect(checkbox).toBeDisabled();
    expect(updateBtn).toBeDisabled();

    vi.spyOn(console, 'error').mockImplementation(() => {});
    act(() => {
      rejectKeep(new Error('save failed'));
    });
    await waitFor(() => expect(keepSwitch).toHaveAttribute('aria-checked', 'false'));
    expect(checkbox).toBeEnabled();
  });

  it('disables dashboard checkbox and keeps downgrade notice visible for external owner on non-own share', async () => {
    tierState.callerTier = 'external';
    const docRow = {
      doc_id: 'd-ext',
      artifact_id: ARTIFACT.artifact_id,
      artifact_code: ARTIFACT.code,
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'Shared HTML',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@company.com',
      visibility: 'company' as const,
      member_user_ids: [],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 1,
      url: `/a/${ARTIFACT.code}`,
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    mockGetSharedDoc.mockResolvedValue(docRow);
    mockGetMonitor.mockResolvedValue(null);

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    expect(await screen.findByRole('button', { name: 'Change to Only me' })).toBeVisible();
    const checkbox = screen.getByRole('checkbox', { name: /Publish as dashboard/i });
    expect(checkbox).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Unshare' })).toBeVisible();
  });

  it('omits hidden title and category when unchecking dashboard before regular share', async () => {
    tierState.callerTier = 'internal';
    mockGetSharedDoc.mockResolvedValue(null);
    mockGetMonitor.mockResolvedValue(null);
    mockShareDocument.mockResolvedValue({
      document: {
        doc_id: 'd-omit',
        artifact_id: ARTIFACT.artifact_id,
        artifact_code: ARTIFACT.code,
        workspace_id: 'ws-1',
        entry_path: 'results/report.html',
        file_name: 'report.html',
        title: 'report',
        owner_user_id: 'u-1',
        owner_name: 'Alice',
        owner_email: 'alice@company.com',
        visibility: 'own',
        member_user_ids: [],
        published_seq: 1,
        keep_updated: false,
        acl_revision: 1,
        url: `/a/${ARTIFACT.code}`,
        created_at: '2026-12-24T00:00:00Z',
        updated_at: '2026-12-24T00:00:00Z',
        can_manage: true,
      },
      cut: true,
    });

    renderWithProviders(
      <PublishDialog open workspaceId="ws-1" path="results/report.html" onClose={() => {}} />,
    );

    const checkbox = await screen.findByRole('checkbox', { name: /Publish as dashboard/i });
    await userEvent.click(checkbox);
    const titleInput = await screen.findByPlaceholderText('Enter dashboard title');
    await userEvent.clear(titleInput);
    await userEvent.type(titleInput, 'Custom Hidden Title');
    await userEvent.click(checkbox);

    const shareBtn = screen.getByRole('button', { name: 'Share' });
    await waitFor(() => expect(shareBtn).toBeEnabled());
    await userEvent.click(shareBtn);

    await waitFor(() => expect(mockShareDocument).toHaveBeenCalledTimes(1));
    expect(mockShareDocument.mock.calls[0][0]).not.toHaveProperty('title');
    expect(mockShareDocument.mock.calls[0][0]).not.toHaveProperty('category');
  });
});
