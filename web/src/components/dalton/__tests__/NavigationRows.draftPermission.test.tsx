import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { localAuthMock } from '@/test/mocks/auth';
vi.mock('@/contexts/AuthContext', (importOriginal) => localAuthMock(importOriginal));
import React from 'react';
import { act, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { createTestQueryClient } from '@/test/utils';
import i18n from '@/i18n';
import { draftKeys, scheduleDraftSave, flushDrafts } from '@/lib/composerDrafts';
import { WorkspaceTreeRow } from '@/pages/ChatAgent/components/NavigationRows';
import type { NavWorkspace } from '@/pages/ChatAgent/hooks/useNavigationData';

vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: { user_id: 'viewer-1' } }) }));
vi.mock('@/pages/ChatAgent/components/groupChats/useGroupChats', () => ({
  useGroupChats: () => ({ chats: [] }),
}));
vi.mock('@/pages/ChatAgent/hooks/forkMutation', () => ({
  usePendingForks: () => [],
}));

const RENAME_STUB = {
  active: false,
  value: '',
  inputRef: React.createRef<HTMLInputElement>(),
  onChange: vi.fn(),
  onCommit: vi.fn(),
  onCancel: vi.fn(),
  onStart: vi.fn(),
  enabled: false,
};

const ACTIONS_STUB = {
  openDuplicate: vi.fn(),
  openMove: vi.fn(),
  openShare: vi.fn(),
  openDelete: vi.fn(),
};

function renderRow(ws: NavWorkspace, isExpanded: boolean, onNewThread: (wsId: string) => void) {
  return render(
    <QueryClientProvider client={createTestQueryClient()}>
      <MemoryRouter>
        <WorkspaceTreeRow
          ws={ws}
          isExpanded={isExpanded}
          isCurrent={false}
          isMobile={false}
          dragDisabled={false}
          threadsData={{ threads: [] }}
          currentThreadId={null}
          currentUserId="viewer-1"
          callerTier="internal"
          wsActions={ACTIONS_STUB}
          rename={RENAME_STUB}
          onToggleWorkspace={vi.fn()}
          onNavigateThread={vi.fn()}
          onNewThread={onNewThread}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('WorkspaceTreeRow new-thread draft permissions', () => {
  const wsId = 'ws-colleague-1';
  const colleagueWs = {
    workspace_id: wsId,
    name: 'Colleague Workspace',
    is_home: false,
    user_id: 'other-user-2',
    effective_web_access: 'ro',
  } as NavWorkspace;

  beforeEach(() => {
    const key = draftKeys.newThread(wsId);
    act(() => {
      scheduleDraftSave(key, { text: 'unsent draft', mentions: [], commands: [], files: [] });
      flushDrafts();
    });
  });

  afterEach(() => {
    const key = draftKeys.newThread(wsId);
    act(() => {
      scheduleDraftSave(key, { text: '', mentions: [], commands: [], files: [] });
      flushDrafts();
    });
  });

  it('hides collapsed draft pencil mark and expanded draft row when caller cannot create threads', () => {
    const onNewThread = vi.fn();

    const collapsed = renderRow(colleagueWs, false, onNewThread);
    expect(screen.queryByRole('img', { name: i18n.t('nav.draftWaiting') })).toBeNull();
    collapsed.unmount();

    const expanded = renderRow(colleagueWs, true, onNewThread);
    expect(expanded.container.querySelector('[data-nav-key="new-draft"]')).toBeNull();
    expect(screen.queryByText(/unsent draft/)).not.toBeInTheDocument();
    expect(onNewThread).not.toHaveBeenCalled();
  });

  it('shows collapsed draft pencil mark and expanded draft row for the owner', () => {
    const ownWs = {
      ...colleagueWs,
      user_id: 'viewer-1',
      effective_web_access: 'owner',
    } as NavWorkspace;
    const onNewThread = vi.fn();

    const collapsed = renderRow(ownWs, false, onNewThread);
    expect(collapsed.container.querySelector('[data-nav-key="new-thread"]')).not.toBeNull();
    expect(screen.getByRole('img', { name: i18n.t('nav.draftWaiting') })).toBeInTheDocument();
    collapsed.unmount();

    const expanded = renderRow(ownWs, true, onNewThread);
    expect(expanded.container.querySelector('[data-nav-key="new-draft"]')).not.toBeNull();
    expect(screen.getByText(/unsent draft/)).toBeInTheDocument();
  });
});
