import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import { Dialog, DialogContent } from '@/components/ui/dialog';
import type { CallerIdentity } from '@/hooks/useCallerIdentity';
import type { OwnedArtifact } from '@/hooks/useArtifact';
import type { Artifact, ArtifactStatus } from '@/types/api';
import type { UseQueryResult } from '@tanstack/react-query';
import { WorkspacePublishReview } from '../WorkspacePublishReview';

const identity: CallerIdentity = {
  tier: 'internal',
  status: 'ready',
  authMode: 'local',
  isPlatform: false,
  isKnown: true,
  isConfirming: false,
  isMultiUserAuth: true,
  isSingleUserOss: false,
  isAdmin: false,
  isInternal: true,
  isExternal: false,
  canActAsOwner: true,
  canPublishPublic: false,
  canInvite: true,
  isTeamCredentialsShared: true,
  canManageCredentials: false,
  isPm: false,
  colleagueSharingEnabled: false,
  getLatestIdentity: () => identity,
  isConfirmingNow: () => false,
  revalidate: vi.fn(async () => undefined),
};

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => identity,
}));

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({
    user: {
      user_id: 'int-1',
      email: 'int@example.com',
      name: 'Internal',
      onboarding_completed: true,
      organization: { id: 'dalton-org', name: 'Acme', suspended: false, teams: [] },
      policy: null,
    },
    isLoading: false,
  }),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      capabilities: new Set(actual.CAPABILITY_IDS),
      hasCapability: () => true,
      capabilityState: () => 'on' as const,
      status: 'ready' as const,
      isLoaded: true,
    }),
  };
});

vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: () => ({
    data: { workspace_id: 'ws-1', name: 'Alpha', status: 'running' },
  }),
}));

vi.mock('@/pages/Monitors/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/Monitors/api')>();
  return {
    ...actual,
    getMonitorByArtifact: vi.fn(async () => null),
    getSharedDocumentByArtifact: vi.fn(async () => null),
    listCompanyMembers: vi.fn(async () => []),
  };
});

describe('WorkspacePublishReview audience entry', () => {
  it('shows only the Dalton visibility selector when API returns audiences: [public, organization]', async () => {
    const artifact: Artifact = {
      artifact_id: 'art-1',
      kind: 'file',
      code: 'code-1',
      url: '/a/code-1',
      workspace_id: 'ws-1',
      path: 'report.html',
      name: 'report.html',
      shared: false,
      shared_at: null,
      revision: 1,
      keep_updated: false,
      kept: false,
      latest_seq: 1,
      shared_seq: 0,
      bound_thread_id: null,
      open_comments: 0,
      unread: 0,
      created_at: '2026-12-22T00:00:00Z',
      legacy_refused: null,
      audience: 'public',
      audiences: ['public', 'organization'],
    };

    const owned = {
      record: artifact,
      query: { isLoading: false, isError: false, isSuccess: true, data: artifact },
    } as unknown as OwnedArtifact;

    const statusQuery = {
      data: {
        latest_seq: 1,
        live_sha256: 'a'.repeat(64),
        page_sha256: 'b'.repeat(64),
        files: [{ path: 'report.html', size: 120 }],
        left_out: [],
        total_size: 120,
        changed: false,
        drift: null,
        over_cap: null,
        root_refs: [],
        shared_on_other_auto_link: false,
      },
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as UseQueryResult<ArtifactStatus, Error>;

    renderWithProviders(
      <Dialog open onOpenChange={() => {}}>
        <DialogContent>
          <WorkspacePublishReview
            open
            owned={owned}
            statusQuery={statusQuery}
            scout={{ holding: false, failed: false, retry: vi.fn(), element: null }}
            workspaceId="ws-1"
            name="report.html"
            onBusy={vi.fn()}
            onClose={vi.fn()}
          />
        </DialogContent>
      </Dialog>,
    );

    expect(await screen.findAllByText(/Who can view|谁能看/)).toHaveLength(1);
    expect(screen.queryByText(/Who can open it|谁可以打开/)).toBeNull();
    expect(screen.queryAllByRole('radio')).toHaveLength(0);
    expect(screen.queryByRole('radiogroup')).toBeNull();
  });
});
