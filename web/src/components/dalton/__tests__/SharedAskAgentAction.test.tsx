import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes, useLocation } from 'react-router';
import { renderWithProviders } from '@/test/utils';
import type { SharedOwnerFileMetadata, SharedPublicFileMetadata, SharedThreadMetadata } from '@/pages/SharedChat/api';

const h = vi.hoisted(() => ({
  auth: { isLoggedIn: true, isInitialized: true, userId: 'u-internal' as string | null },
  identity: {
    isKnown: true,
    isInternal: true,
    isExternal: false,
    isConfirming: false,
    status: 'ready' as 'loading' | 'ready' | 'error',
  },
  caps: new Set<string>(['colleague_sharing']),
  homeWorkspaceId: 'ws-home-me',
  callerIdentityEnabledArgs: [] as Array<boolean | undefined>,
  capabilitiesEnabledArgs: [] as Array<boolean | undefined>,
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => h.auth,
}));

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'light', setTheme: () => {} }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (opts?: { enabled?: boolean }) => {
    h.callerIdentityEnabledArgs.push(opts?.enabled);
    return {
      ...h.identity,
      tier: h.identity.isExternal ? 'external' : h.identity.isInternal ? 'internal' : 'unknown',
      authMode: 'local',
      isPlatform: false,
      isMultiUserAuth: true,
      isSingleUserOss: false,
      isAdmin: false,
      canActAsOwner: h.identity.isInternal,
      canPublishPublic: false,
      canInvite: h.identity.isInternal,
      isTeamCredentialsShared: true,
      canManageCredentials: false,
      isPm: false,
      colleagueSharingEnabled: h.caps.has('colleague_sharing'),
      getLatestIdentity: () => ({ ...h.identity }),
      isConfirmingNow: () => h.identity.isConfirming,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: (opts?: { enabled?: boolean }) => {
    h.capabilitiesEnabledArgs.push(opts?.enabled);
    return {
      hasCapability: (cap: string) => h.caps.has(cap),
      artifactCommentsEnabled: true,
    };
  },
}));

vi.mock('@/hooks/useHomeWorkspace', () => ({
  resolveChatWorkspace: vi.fn(async () => h.homeWorkspaceId),
}));

vi.mock('@/pages/SharedChat/SharedVersion', () => ({
  SharedVersion: () => <div data-testid="shared-version">file-body</div>,
}));

vi.mock('@/pages/SharedChat/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/SharedChat/api')>();
  return {
    ...actual,
    replaySharedThread: vi.fn(async (_token: string, onEvent: (e: unknown) => void) => {
      onEvent({ event: 'user_message', turn_index: 0, role: 'user', content: 'Hello' });
      onEvent({ event: 'replay_done' });
    }),
    getSharedFiles: vi.fn(async () => []),
    readSharedFile: vi.fn(async () => ''),
    downloadSharedFile: vi.fn(async () => undefined),
    downloadServedFile: vi.fn(async () => undefined),
  };
});

vi.mock('@/pages/ChatAgent/hooks/useAnalystDispatchStatus', () => ({
  DispatchStatusProvider: ({ children }: { children: React.ReactNode }) => children,
}));
vi.mock('@/pages/ChatAgent/components/MessageList', () => ({
  default: () => <div data-testid="message-list" />,
}));
vi.mock('@/pages/ChatAgent/components/FilePanel', () => ({ default: () => null }));
vi.mock('@/pages/ChatAgent/contexts/WorkspaceContext', () => ({
  WorkspaceProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

vi.mock('@/hooks/useArtifact', () => ({
  useEnsureArtifact: () => vi.fn(),
  useArtifactRecord: () => ({ data: null }),
}));
vi.mock('@/pages/ChatAgent/components/filePanel/useArtifactVersionView', () => ({
  useArtifactVersionView: () => ({ record: null, version: null, versions: [], select: vi.fn() }),
  versionReducer: (s: unknown) => s,
}));
vi.mock('@/pages/ChatAgent/components/filePanel/useAnsweredElsewhere', () => ({
  useAnsweredElsewhere: () => {},
}));
vi.mock('@/pages/ChatAgent/components/viewers/HtmlViewer', () => ({
  default: () => <div data-testid="html-viewer" />,
}));
vi.mock('@/pages/ChatAgent/components/viewers/html/ArtifactFrames', () => ({
  ArtifactFrames: () => <div data-testid="artifact-frames" />,
}));
vi.mock('@/lib/threadLifecycle/ThreadLifecycleFeed', () => ({
  ThreadLifecycleFeed: () => null,
}));
vi.mock('@/lib/dalton/useCanCommentInOwnWorkspace', () => ({
  useOwnerArtifactAccess: () => ({
    canComment: false,
    commentSurface: {},
    canShowVersionPicker: false,
    versionView: { record: null, version: null, versions: [], select: vi.fn() },
    canShowPublish: false,
    publishDisabled: false,
  }),
}));
vi.mock('@/lib/dalton/headerUnshare', () => ({
  useDaltonArtifactUnshareVisible: () => false,
}));

import { resolveChatWorkspace } from '@/hooks/useHomeWorkspace';
import SharedPageView from '@/pages/SharedChat/SharedPageView';
import SharedChatView from '@/pages/SharedChat/SharedChatView';
import OwnerArtifactView from '@/pages/SharedChat/OwnerArtifactView';
import SharedFileView from '@/pages/SharedChat/SharedFileView';

function NavCapture() {
  const loc = useLocation();
  return (
    <div data-testid="nav-capture">
      <span data-testid="nav-path">{loc.pathname}</span>
      <span data-testid="nav-state">{JSON.stringify(loc.state)}</span>
    </div>
  );
}

const FILE_CODE = 'fileCode123';
const CHAT_CODE = 'chatCode456';

const publicFileMetadata: SharedPublicFileMetadata = {
  kind: 'file',
  access: 'public',
  audience: 'public',
  artifact_id: 'art-1',
  name: 'report.html',
  path: 'report.html',
  title: 'Q3 Report',
  seq: 1,
  frame_base: '/api/v1/dalton/monitors/g/d1.TEMP_GRANT/',
  isolated: false,
  expires_in: 3600,
};

const ownerHtmlMetadata: SharedOwnerFileMetadata = {
  kind: 'file',
  access: 'owner',
  artifact_id: 'art-2',
  workspace_id: 'ws-owner',
  shared: false,
  latest_seq: 1,
  name: 'own.html',
  path: 'own.html',
  frame_base: '/api/v1/wsfiles/s/g-owner/',
  expires_in: 3600,
};

const ownerFileMetadata: SharedOwnerFileMetadata = {
  kind: 'file',
  access: 'owner',
  artifact_id: 'art-3',
  workspace_id: 'ws-owner',
  shared: false,
  latest_seq: 1,
  name: 'notes.md',
  path: 'notes.md',
  frame_base: '/api/v1/wsfiles/s/g-owner/',
  expires_in: 3600,
};

const sharedThreadMetadata: SharedThreadMetadata = {
  kind: 'thread',
  thread_id: 't-shared-1',
  msg_type: 'chat',
  title: 'Shared thread',
  workspace_name: 'Team WS',
  permissions: { allow_files: false, allow_download: false },
  created_at: '2026-12-24T00:00:00Z',
  updated_at: '2026-12-24T00:00:00Z',
};

describe('SharedAskAgentAction', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.auth = { isLoggedIn: true, isInitialized: true, userId: 'u-internal' };
    h.identity = {
      isKnown: true,
      isInternal: true,
      isExternal: false,
      isConfirming: false,
      status: 'ready',
    };
    h.caps = new Set(['colleague_sharing']);
    h.homeWorkspaceId = 'ws-home-me';
    h.callerIdentityEnabledArgs = [];
    h.capabilitiesEnabledArgs = [];
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, text: async () => '# Notes', blob: async () => new Blob() })));
  });

  it('shows Ask my agent on file share page and navigates to Home with canonical /a/ link draft', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <Routes>
        <Route path="/a/:shareToken" element={<SharedPageView code={FILE_CODE} metadata={publicFileMetadata} onStale={() => {}} />} />
        <Route path="/chat/t/__default__" element={<NavCapture />} />
      </Routes>,
      { route: `/a/${FILE_CODE}` },
    );

    const btn = await screen.findByRole('button', { name: 'Ask my agent' });
    await user.click(btn);

    await waitFor(() => {
      expect(screen.getByTestId('nav-path')).toHaveTextContent('/chat/t/__default__');
    });
    expect(resolveChatWorkspace).toHaveBeenCalledTimes(1);
    const state = JSON.parse(screen.getByTestId('nav-state').textContent || '{}') as Record<string, unknown>;
    expect(state).toEqual({
      workspaceId: 'ws-home-me',
      draftMessage: `${window.location.origin}/a/${FILE_CODE} `,
      draftAppend: true,
    });
    expect(state.initialMessage).toBeUndefined();
    expect(state.hiddenOpener).toBeUndefined();
    expect(state.handoff).toBeUndefined();
    expect(String(state.draftMessage)).not.toContain('TEMP_GRANT');
  });

  it('converts /shared/<code> file route to canonical /a/<code> link in draft', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <Routes>
        <Route path="/shared/:shareToken" element={<SharedPageView code={FILE_CODE} metadata={publicFileMetadata} onStale={() => {}} />} />
        <Route path="/chat/t/__default__" element={<NavCapture />} />
      </Routes>,
      { route: `/shared/${FILE_CODE}` },
    );

    await user.click(await screen.findByRole('button', { name: 'Ask my agent' }));

    await waitFor(() => {
      expect(screen.getByTestId('nav-path')).toHaveTextContent('/chat/t/__default__');
    });
    const state = JSON.parse(screen.getByTestId('nav-state').textContent || '{}') as Record<string, unknown>;
    expect(state.draftMessage).toBe(`${window.location.origin}/a/${FILE_CODE} `);
    expect(state.draftAppend).toBe(true);
    expect(state.workspaceId).toBe('ws-home-me');
  });

  it('shows Ask my agent in shared chat footer and converts /shared/<code> to /s/<code> without using grant token', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <Routes>
        <Route path="/shared/:shareToken" element={<SharedChatView shareToken={CHAT_CODE} access="secret-grant-token" metadata={sharedThreadMetadata} />} />
        <Route path="/chat/t/__default__" element={<NavCapture />} />
      </Routes>,
      { route: `/shared/${CHAT_CODE}` },
    );

    const btn = await screen.findByRole('button', { name: 'Ask my agent' });
    await user.click(btn);

    await waitFor(() => {
      expect(screen.getByTestId('nav-path')).toHaveTextContent('/chat/t/__default__');
    });
    const state = JSON.parse(screen.getByTestId('nav-state').textContent || '{}') as Record<string, unknown>;
    expect(state).toEqual({
      workspaceId: 'ws-home-me',
      draftMessage: `${window.location.origin}/s/${CHAT_CODE} `,
      draftAppend: true,
    });
    expect(state.initialMessage).toBeUndefined();
    expect(String(state.draftMessage)).not.toContain('secret-grant-token');
  });

  it.each([
    [
      'anonymous visitor',
      () => {
        h.auth = { isLoggedIn: false, isInitialized: true, userId: null };
        h.identity = { isKnown: false, isInternal: false, isExternal: false, isConfirming: false, status: 'loading' };
      },
      false,
      false,
    ],
    [
      'external member',
      () => {
        h.identity = { isKnown: true, isInternal: false, isExternal: true, isConfirming: false, status: 'ready' };
      },
      undefined,
      false,
    ],
    [
      'unconfirmed identity',
      () => {
        h.identity = { isKnown: false, isInternal: false, isExternal: false, isConfirming: true, status: 'loading' };
      },
      undefined,
      false,
    ],
    [
      'missing colleague_sharing capability',
      () => {
        h.caps = new Set();
      },
      undefined,
      true,
    ],
  ])('hides button for %s on both file and chat share pages without extra requests', async (_label, setup, expectedIdentityCalls, expectedCapsEnabled) => {
    setup();
    const { unmount } = renderWithProviders(
      <Routes>
        <Route path="/a/:shareToken" element={<SharedPageView code={FILE_CODE} metadata={publicFileMetadata} onStale={() => {}} />} />
      </Routes>,
      { route: `/a/${FILE_CODE}` },
    );
    await screen.findByTestId('shared-version');
    expect(screen.queryByRole('button', { name: 'Ask my agent' })).toBeNull();
    if (expectedIdentityCalls === false) {
      expect(h.callerIdentityEnabledArgs).toHaveLength(0);
      expect(h.capabilitiesEnabledArgs).toHaveLength(0);
    } else {
      expect(h.capabilitiesEnabledArgs.every((v) => v === expectedCapsEnabled)).toBe(true);
    }
    unmount();

    h.callerIdentityEnabledArgs = [];
    h.capabilitiesEnabledArgs = [];
    renderWithProviders(
      <Routes>
        <Route path="/s/:shareToken" element={<SharedChatView shareToken={CHAT_CODE} metadata={sharedThreadMetadata} />} />
      </Routes>,
      { route: `/s/${CHAT_CODE}` },
    );
    await screen.findByTestId('message-list');
    expect(screen.queryByRole('button', { name: 'Ask my agent' })).toBeNull();
    if (expectedIdentityCalls === false) {
      expect(h.callerIdentityEnabledArgs).toHaveLength(0);
      expect(h.capabilitiesEnabledArgs).toHaveLength(0);
    } else {
      expect(h.capabilitiesEnabledArgs.every((v) => v === expectedCapsEnabled)).toBe(true);
    }
  });

  it('does not render Ask my agent on owner file views', async () => {
    const { unmount } = renderWithProviders(
      <OwnerArtifactView code={FILE_CODE} metadata={ownerHtmlMetadata} />,
    );
    expect(await screen.findByTestId('html-viewer')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Ask my agent' })).toBeNull();
    unmount();

    renderWithProviders(
      <SharedFileView code={FILE_CODE} metadata={ownerFileMetadata} />,
    );
    expect(screen.queryByRole('button', { name: 'Ask my agent' })).toBeNull();
  });
});
