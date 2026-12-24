import { fireEvent, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderWithProviders } from '@/test/utils';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import type { MonitorSummary, SharedDocumentSummary } from '@/pages/Monitors/api';
import type { SharedOwnerFileMetadata } from '../api';

const h = vi.hoisted(() => ({
  identity: {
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
    colleagueSharingEnabled: true,
  } as CallerIdentitySnapshot,
  record: {
    artifact_id: 'art-1',
    code: 'c1',
    path: 'results/report.html',
    shared: false,
    latest_seq: 1,
  },
  monitor: null as MonitorSummary | null,
  sharedDoc: null as SharedDocumentSummary | null,
  // DALTON-HOOK(external-share-guard): test state for version view & comment surface switch
  version: null as number | null,
  artifactCommentsEnabled: true,
}));

// DALTON-HOOK(artifact-publishing-off): mock deployment comment switch
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      ...actual.useCapabilities(),
      artifactCommentsEnabled: h.artifactCommentsEnabled,
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (): CallerIdentity => ({
    ...h.identity,
    getLatestIdentity: () => ({ ...h.identity }),
    isConfirmingNow: () => h.identity.isConfirming,
    revalidate: vi.fn(async () => undefined),
  }),
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => false,
}));

vi.mock('@/lib/threadLifecycle/ThreadLifecycleFeed', () => ({
  ThreadLifecycleFeed: () => null,
}));

vi.mock('@/pages/Monitors/api', () => ({
  getMonitorByArtifact: vi.fn(async () => h.monitor),
  getSharedDocumentByArtifact: vi.fn(async () => h.sharedDoc),
}));

vi.mock('../../ChatAgent/components/PublishDialog', () => ({
  default: ({ unshareOnly }: { unshareOnly?: boolean }) => (
    <div data-testid="publish-dialog" data-unshare-only={String(Boolean(unshareOnly))} />
  ),
}));

vi.mock('../../ChatAgent/components/filePanel/useArtifactVersionView', () => ({
  useArtifactVersionView: () => ({
    record: h.record,
    version: h.version, // DALTON-HOOK(external-share-guard)
    entry: h.version === null ? null : { seq: h.version, entry_path: 'results/report.html' },
    missing: false,
    failed: false,
    retry: vi.fn(),
    updatedTo: null,
    pick: vi.fn(),
    versions: [],
    onView: vi.fn(),
  }),
  versionReducer: (s: unknown) => s,
}));

vi.mock('../../ChatAgent/components/viewers/HtmlViewer', () => ({
  default: ({ servePrefix }: { servePrefix?: string }) => (
    <div data-testid="readonly-html-viewer" data-serve-prefix={servePrefix ?? ''} />
  ),
}));

vi.mock('../../ChatAgent/components/viewers/html/ArtifactFrames', async () => {
  // DALTON-HOOK(external-share-guard): capture versionView and CommentSurfaceContext
  const { useCommentSurface } = await import('../../ChatAgent/components/viewers/html/comments/commentSurface');
  return {
    ArtifactFrames: ({ view }: { view?: { versionView?: { version: number | null } } }) => {
      const surface = useCommentSurface();
      return (
        <div
          data-testid="owner-artifact-frames"
          data-version={view?.versionView?.version == null ? 'live' : String(view.versionView.version)}
          data-surface-readonly={String(Boolean(surface.readOnly))}
          data-surface-cleanup={String(Boolean(surface.allowCleanup))}
        />
      );
    },
  };
});

vi.mock('../../ChatAgent/components/viewers/html/ArtifactVersionPicker', () => ({
  ArtifactVersionPicker: () => <div data-testid="artifact-version-picker" />,
}));

vi.mock('../../ChatAgent/components/viewers/html/comments/CommentTools', () => ({
  CommentTools: ({ modeDisabled }: { modeDisabled?: boolean }) => (
    <div data-testid="comment-tools" data-mode-disabled={String(Boolean(modeDisabled))} />
  ),
}));

import OwnerArtifactView from '../OwnerArtifactView';

const METADATA: SharedOwnerFileMetadata = {
  kind: 'file',
  workspace_id: 'ws-1',
  path: 'results/report.html',
  name: 'report.html',
  frame_base: '/api/v1/wsfiles/g/grant-1/',
  shared: false,
} as SharedOwnerFileMetadata;

function setIdentity(overrides: Partial<CallerIdentitySnapshot>) {
  h.identity = {
    ...h.identity,
    ...overrides,
  };
}

describe('OwnerArtifactView permissions', () => {
  beforeEach(() => {
    h.record = {
      artifact_id: 'art-1',
      code: 'c1',
      path: 'results/report.html',
      shared: false,
      latest_seq: 1,
    };
    h.monitor = null;
    h.sharedDoc = null;
    h.version = null; // DALTON-HOOK(external-share-guard)
    h.artifactCommentsEnabled = true; // DALTON-HOOK(artifact-publishing-off)
    setIdentity({
      tier: 'internal',
      status: 'ready',
      isKnown: true,
      isConfirming: false,
      isAdmin: false,
      isInternal: true,
      isExternal: false,
      canActAsOwner: true,
      canPublishPublic: false,
    });
  });

  it('renders CommentTools and ArtifactFrames for internal/admin owners', () => {
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(screen.getByTestId('comment-tools')).toBeInTheDocument();
    expect(screen.getByTestId('owner-artifact-frames')).toBeInTheDocument();
    expect(screen.queryByTestId('readonly-html-viewer')).toBeNull();
  });

  // DALTON-HOOK(external-share-guard): external owner sees live file + CommentTools, no version picker / ?v=N / Publish
  it('renders live-only ArtifactFrames and CommentTools while hiding version picker and Publish for external members even on ?v=N', () => {
    h.version = 2;
    setIdentity({
      tier: 'external',
      status: 'ready',
      isKnown: true,
      isConfirming: false,
      isInternal: false,
      isExternal: true,
      canActAsOwner: false,
    });
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(screen.getByTestId('comment-tools')).toHaveAttribute('data-mode-disabled', 'false');
    expect(screen.getByTestId('owner-artifact-frames')).toHaveAttribute('data-version', 'live');
    expect(screen.queryByTestId('artifact-version-picker')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Share$/i })).toBeNull();
    expect(screen.queryByTestId('readonly-html-viewer')).toBeNull();
  });

  // DALTON-HOOK(artifact-publishing-off): comment switch off keeps ArtifactFrames with read-only cleanup surface
  it('keeps ArtifactFrames with a read-only cleanup CommentSurfaceContext when artifact comments are disabled', () => {
    h.artifactCommentsEnabled = false;
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(screen.getByTestId('comment-tools')).toBeInTheDocument();
    const frames = screen.getByTestId('owner-artifact-frames');
    expect(frames).toHaveAttribute('data-surface-readonly', 'true');
    expect(frames).toHaveAttribute('data-surface-cleanup', 'true');
    expect(screen.queryByTestId('readonly-html-viewer')).toBeNull();
  });

  it('hides CommentTools and renders read-only HtmlViewer frame while identity is unknown/loading', () => {
    setIdentity({
      tier: 'unknown',
      status: 'loading',
      isKnown: false,
      isConfirming: true,
      isInternal: false,
      isExternal: false,
      canActAsOwner: false,
    });
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(screen.queryByTestId('comment-tools')).toBeNull();
    expect(screen.queryByTestId('owner-artifact-frames')).toBeNull();
    expect(screen.getByTestId('readonly-html-viewer')).toBeInTheDocument();
  });

  it('keeps standalone stop-sharing action enabled for shared files and historical public monitors during identity error and revalidation, opening unshareOnly PublishDialog', async () => {
    // 1. Shared file with identity query error: Publish is hidden, standalone stop-sharing stays enabled and opens unshareOnly dialog.
    h.record = { ...h.record, shared: true };
    setIdentity({
      tier: 'unknown',
      status: 'error',
      isKnown: false,
      isConfirming: false,
      isInternal: false,
      isExternal: false,
      canActAsOwner: false,
    });
    const view1 = renderWithProviders(
      <OwnerArtifactView code="c1" metadata={{ ...METADATA, shared: true }} />,
    );
    expect(screen.queryByRole('button', { name: /^Share$/i })).toBeNull();
    const stopBtn1 = screen.getByRole('button', { name: /Stop sharing|Unshare/i });
    expect(stopBtn1).toBeEnabled();
    fireEvent.click(stopBtn1);
    expect(screen.getByTestId('publish-dialog')).toHaveAttribute('data-unshare-only', 'true');
    view1.unmount();

    // 2. Historical public monitor (shared=false, monitor.visibility='public') while identity is confirming:
    // Publish is disabled, standalone stop-sharing stays enabled and opens unshareOnly dialog.
    h.record = { ...h.record, shared: false };
    h.monitor = {
      monitor_id: 'mon-pub',
      slug: 'pub-slug',
      artifact_id: 'art-1',
      workspace_id: 'ws-1',
      title: 'Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as unknown as MonitorSummary;
    setIdentity({
      tier: 'admin',
      status: 'ready',
      isKnown: true,
      isConfirming: true,
      isAdmin: true,
      isInternal: true,
      isExternal: false,
      canActAsOwner: true,
      canPublishPublic: true,
    });
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(screen.getByRole('button', { name: /^Share$/i })).toBeDisabled();
    const stopBtn2 = await screen.findByRole('button', { name: /Stop sharing|Unshare/i });
    expect(stopBtn2).toBeEnabled();
    fireEvent.click(stopBtn2);
    expect(screen.getByTestId('publish-dialog')).toHaveAttribute('data-unshare-only', 'true');
  });

  // DALTON-HOOK(monitors): verify OwnerArtifactView reuses doc ?? monitor precedence for Stop sharing
  it('decides Stop sharing using shared document row over monitor row', async () => {
    h.record = { ...h.record, shared: false };
    h.monitor = {
      monitor_id: 'mon-stale',
      slug: 'stale-slug',
      artifact_id: 'art-1',
      workspace_id: 'ws-1',
      title: 'Stale Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    } as unknown as MonitorSummary;
    h.sharedDoc = {
      doc_id: 'doc-own',
      artifact_id: 'art-1',
      artifact_code: 'c1',
      workspace_id: 'ws-1',
      entry_path: 'results/report.html',
      file_name: 'report.html',
      title: 'Own Doc',
      owner_user_id: 'u-1',
      owner_name: 'Alice',
      owner_email: 'alice@example.com',
      visibility: 'own',
      member_user_ids: [],
      published_seq: 1,
      keep_updated: false,
      acl_revision: 2,
      url: '/a/c1',
      created_at: '2026-12-24T00:00:00Z',
      updated_at: '2026-12-24T00:00:00Z',
      can_manage: true,
    };
    const v1 = renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    await screen.findByRole('button', { name: /^Share$/i });
    expect(screen.queryByRole('button', { name: /Stop sharing|Unshare/i })).toBeNull();
    v1.unmount();

    h.monitor = null;
    h.sharedDoc = { ...h.sharedDoc, visibility: 'company' };
    renderWithProviders(<OwnerArtifactView code="c1" metadata={METADATA} />);
    expect(await screen.findByRole('button', { name: /Stop sharing|Unshare/i })).toBeEnabled();
  });
});
