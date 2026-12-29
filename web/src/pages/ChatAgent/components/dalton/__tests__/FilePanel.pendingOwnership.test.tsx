import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import { userLocalStorage } from '@/lib/userStorage';
import { threadTabsStorageKey } from '../../filePanel/freshStrips';

const mocks = vi.hoisted(() => ({
  getPreviewUrl: vi.fn<(workspaceId: string, port: number, command?: string, force?: boolean) => Promise<{ url: string }>>(
    async () => ({ url: 'https://preview.example.test/' }),
  ),
  useWorkspaceFileGrant: vi.fn<(workspaceId: string | null | undefined) => { data: undefined; error: null; refetch: () => void }>(
    () => ({ data: undefined, error: null, refetch: vi.fn() }),
  ),
}));

vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  readWorkspaceFile: vi.fn(async () => ({ content: '<h1>Report</h1>', mime: 'text/html', truncated: false, from: { kind: 'live' } })),
  getBackupStatus: vi.fn(async () => ({ backed_up: [], modified: [], files_backup: true })),
  getPreviewUrl: (workspaceId: string, port: number, command?: string, force?: boolean) =>
    mocks.getPreviewUrl(workspaceId, port, command, force),
}));
vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: (id: string) => ({ data: { status: 'running', name: id, workspace_id: id } }),
}));
vi.mock('@/hooks/useWorkspaceFileGrant', () => ({
  useWorkspaceFileGrant: (workspaceId: string | null | undefined) => mocks.useWorkspaceFileGrant(workspaceId),
}));
vi.mock('@/hooks/useArtifact', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useArtifactVersions: () => ({ data: undefined }),
  useArtifactRecord: () => ({ data: undefined }),
  useOwnedArtifact: () => ({ record: undefined }),
  useArtifactComments: () => ({ data: [] }),
  useArtifactStatus: () => ({ data: undefined }),
  useArtifactDestinations: () => ({ data: undefined }),
  useArtifactBinding: () => ({ bind: { mutate: vi.fn() }, unbind: { mutate: vi.fn() } }),
  useArtifactPublishing: () => ({ publish: { mutateAsync: vi.fn(), isPending: false } }),
  useEnsureArtifact: () => vi.fn(),
  sharedSeq: () => 0,
}));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'dark' }) }));

import FilePanel from '../../FilePanel';

const WS = 'ws-target';
const THREAD = 't1';
const STORAGE_KEY = threadTabsStorageKey(WS, THREAD);
const SAVED_STRIP = JSON.stringify({
  tabs: [{ id: 'tab-saved', kind: 'file', path: 'existing.md', preview: false }],
  activeId: 'tab-saved',
});

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  userLocalStorage.setItem(STORAGE_KEY, SAVED_STRIP);
});

describe('FilePanel — pending ownership gate', () => {
  it('renders only the loading strip without firing grant or preview requests until settled, then handles the target and keeps saved tabs', async () => {
    const onTargetHandled = vi.fn();
    const onClose = vi.fn();
    const onReturnHome = vi.fn();
    const target = { kind: 'file' as const, path: 'report.html', seq: 1 };

    const { rerender, container } = renderWithProviders(
      <FilePanel
        workspaceId={WS}
        threadId={THREAD}
        files={['existing.md', 'report.html']}
        target={target}
        onTargetHandled={onTargetHandled}
        onClose={onClose}
        onReturnHome={onReturnHome}
        returnLabel="Home"
        pending
      />,
    );

    // Only the loading strip is mounted: a way back from here would leave the target to the source workspace.
    expect(container.querySelector('[aria-busy="true"]')).not.toBeNull();
    expect(screen.queryByRole('button', { name: 'Home' })).toBeNull();
    expect(screen.queryByText('report.html')).toBeNull();
    expect(onTargetHandled).not.toHaveBeenCalled();
    expect(mocks.useWorkspaceFileGrant).not.toHaveBeenCalled();
    expect(mocks.getPreviewUrl).not.toHaveBeenCalled();
    expect(userLocalStorage.getItem(STORAGE_KEY)).toBe(SAVED_STRIP);

    // Once ownership settles as owned/writable, WorkspacePanel mounts, processes
    // the held target, and keeps the previously saved tab in storage.
    rerender(
      <FilePanel
        workspaceId={WS}
        threadId={THREAD}
        files={['existing.md', 'report.html']}
        target={target}
        onTargetHandled={onTargetHandled}
        onClose={onClose}
        onReturnHome={onReturnHome}
        returnLabel="Home"
        pending={false}
        readOnly={false}
        teamReadOnly={false}
        singleFileMode={false}
      />,
    );

    await waitFor(() => expect(onTargetHandled).toHaveBeenCalledWith(1));
    const stored = JSON.parse(userLocalStorage.getItem(STORAGE_KEY) ?? '{}') as {
      tabs?: Array<{ path?: string }>;
    };
    expect(stored.tabs?.some((tab) => tab.path === 'existing.md')).toBe(true);
    expect(stored.tabs?.some((tab) => tab.path === 'report.html')).toBe(true);
  });
});

describe('FilePanel: the workspace settings entry', () => {
  const entry = () => screen.queryByRole('button', { name: 'Workspace settings' });
  const panel = (colleague: boolean) => (
    <FilePanel workspaceId={WS} threadId={THREAD} files={['existing.md']} onClose={vi.fn()} readOnly={false} teamReadOnly={colleague} singleFileMode={false} />
  );

  it("is the owner's, not a colleague's", async () => {
    userLocalStorage.removeItem(STORAGE_KEY);
    const { rerender } = renderWithProviders(panel(false));
    await waitFor(() => expect(entry()).toBeInTheDocument());
    rerender(panel(true));
    await waitFor(() => expect(entry()).not.toBeInTheDocument());
  });
});
