/** The `@` menu's shared workspaces, with those colleagues opened to the caller. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import React from 'react';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useMentionMenu } from '@/components/ui/chat-input.useMentionMenu';
import { useSharedWorkspaceIds } from '@/hooks/useSharedWorkspaces';
import { useColleagueWorkspace } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { usePaletteAccess } from '../paletteAccess';
import { useMentionSharedIds } from '../mentionSharedIds';

vi.mock('@/config/daltonAuth', async (actual) => ({ ...(await actual<object>()), isDaltonAuth: true }));
vi.mock('@/hooks/useSharedWorkspaces', () => ({ useSharedWorkspaceIds: vi.fn() }));
vi.mock('@/hooks/useBots', () => ({
  useBots: () => ({ data: [{ bot_id: 'b1', name: 'Sage', handle: 'sage', settings: {}, thread_id: 'chat-b1' }], isPending: false, enabled: true }),
  useBotThreads: () => ({ data: undefined, isLoading: false }),
}));
vi.mock('@/pages/ChatAgent/utils/api', () => {
  const thread = (id: string, workspace_id: string) => ({ thread_id: id, title: id, handle: `${id}-4821`, workspace_id, updated_at: '2026-12-20T00:00:00Z' });
  return {
    getWorkspaceThreads: vi.fn(async (id: string) => ({ threads: [thread('here', id)] })),
    getRecentThreads: vi.fn(async () => ({ threads: [thread('mine', 'ws-own')] })),
  };
});
vi.mock('@/pages/ChatAgent/components/dalton/TeamSharing', () => ({ useColleagueWorkspace: vi.fn() }));
vi.mock('../paletteAccess', () => ({ usePaletteAccess: vi.fn() }));

const access = (ids: string[], permissionsLoading = false, teamUnread = permissionsLoading) => vi.mocked(usePaletteAccess).mockReturnValue({
  teamWorkspaceById: new Map(ids.map((id) => [id, {}])), permissionsLoading, teamUnread,
} as unknown as ReturnType<typeof usePaletteAccess>);

const openedByColleague = (isColleague: boolean) => vi.mocked(useColleagueWorkspace).mockReturnValue(
  { isColleague } as ReturnType<typeof useColleagueWorkspace>,
);
beforeEach(() => openedByColleague(false));

describe('useMentionSharedIds', () => {
  beforeEach(() => {
    vi.mocked(useSharedWorkspaceIds).mockReturnValue({ ids: new Set(['ws-shared']), pending: false });
  });

  it("adds colleagues' workspaces, and keeps one set while they are the same", () => {
    access(['ws-colleague']);
    const { result, rerender } = renderHook(() => useMentionSharedIds(null));
    expect([...result.current.ids!]).toEqual(['ws-shared', 'ws-colleague']);
    const first = result.current.ids;
    access(['ws-colleague']);
    rerender();
    expect(result.current.ids).toBe(first);
  });

  it('counts the open workspace as soon as its own record names a colleague', () => {
    access([]);
    openedByColleague(true);
    expect([...renderHook(() => useMentionSharedIds('ws-new')).result.current.ids!]).toEqual(['ws-shared', 'ws-new']);
  });

  it('is unknown, still coming, while what the caller may open is read', () => {
    access([], true);
    expect(renderHook(() => useMentionSharedIds(null)).result.current).toEqual({ ids: undefined, pending: true });
  });

  it("is unknown, not empty, once reading colleagues' workspaces has failed", () => {
    access([], false, true);
    expect(renderHook(() => useMentionSharedIds(null)).result.current).toEqual({ ids: undefined, pending: false });
  });
});

describe("the @ menu in a colleague's workspace", () => {
  it("names none of the caller's own threads when the colleague list could not be read", async () => {
    vi.mocked(useSharedWorkspaceIds).mockReturnValue({ ids: new Set(), pending: false });
    access([], false, true);
    const client = new QueryClient();
    const { result } = renderHook(() => useMentionMenu({ threadId: null, workspaceId: 'ws-colleague' }, true, ''), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    expect(result.current.confinedTo).toBe('ws-colleague');
    expect(result.current.groups.flatMap((g) => g.rows)).toMatchObject([{ kind: 'thread', thread: { threadId: 'here' } }]);
  });

  it("offers that workspace's threads by their ids, and none of the caller's own threads or bots", async () => {
    vi.mocked(useSharedWorkspaceIds).mockReturnValue({ ids: new Set(), pending: false });
    access(['ws-colleague']);
    const client = new QueryClient();
    const { result } = renderHook(() => useMentionMenu({ threadId: null, workspaceId: 'ws-colleague' }, true, ''), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    await waitFor(() => expect(result.current.groups).toHaveLength(1));
    expect(result.current.confinedTo).toBe('ws-colleague');
    expect(result.current.groups[0].rows).toMatchObject([{ kind: 'thread', thread: { threadId: 'here', ref: 'here' } }]);
  });
});
