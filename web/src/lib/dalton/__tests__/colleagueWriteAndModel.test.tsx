import { describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import React from 'react';
import { createTestQueryClient } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import { resolveNavWorkspacePermissions } from '../navPermissions';
import { useColleagueWorkspace } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { useThreadWriteAccess } from '../useThreadWriteAccess';
import { useThreadSubagents } from '@/pages/ChatAgent/hooks/useThreadSubagents';
import type { Thread } from '@/types/api';

const state = vi.hoisted(() => ({
  tier: 'internal' as 'admin' | 'internal' | 'external' | 'unknown',
  status: 'ready' as 'ready' | 'loading' | 'error',
  isConfirming: false,
  isInternal: true,
  isAdmin: false,
  isExternal: false,
  canActAsOwner: true,
}));

vi.mock('@/config/daltonAuth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/daltonAuth')>()),
  isDaltonAuth: true,
}));

vi.mock('@/config/brand', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/brand')>()),
  isDaltonBuild: true,
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    tier: state.tier,
    status: state.status,
    isPlatform: false,
    isConfirming: state.isConfirming,
    isInternal: state.isInternal,
    isAdmin: state.isAdmin,
    isExternal: state.isExternal,
    canActAsOwner: state.canActAsOwner,
  }),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      ...actual.useCapabilities(),
      hasCapability: (req: string) => req === 'colleague_sharing',
      isLoaded: true,
      status: 'ready' as const,
    }),
  };
});

vi.mock('@/hooks/useSharedWorkspaces', () => ({
  useSharedWorkspaces: () => ({ enabled: false, isLoading: false, isError: false, data: undefined }),
}));

vi.mock('@/hooks/useFeatures', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useFeatures')>();
  return {
    ...actual,
    isFeatureEnabled: () => false,
  };
});

function wrap(qc: ReturnType<typeof createTestQueryClient>) {
  return ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
}

describe('colleague write gating, owner model save, and nav fail-closed', () => {
  it('keeps an external member with stale team cache unavailable (cannot write or comment)', () => {
    state.tier = 'external';
    state.isInternal = false;
    state.isAdmin = false;
    state.isExternal = true;
    state.canActAsOwner = false;
    state.status = 'ready';
    state.isConfirming = false;

    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-ext', email: 'ext@test' });
    qc.setQueryData(queryKeys.workspaces.team(), {
      members: [
        {
          user_id: 'u-owner',
          email: 'owner@test',
          display_name: 'Owner',
          workspaces: [
            {
              workspace_id: 'ws-shared',
              user_id: 'u-owner',
              owner_name: 'Owner',
              owner_email: 'owner@test',
              name: 'Shared WS',
              shared: true,
            },
          ],
        },
      ],
    });
    const { result } = renderHook(
      () => useColleagueWorkspace('ws-shared', { user_id: 'u-owner', name: 'Shared WS', can_write: true }),
      { wrapper: wrap(qc) },
    );
    expect(result.current.isColleague).toBe(true);
    expect(result.current.isUnavailable).toBe(true);
    expect(result.current.canComment).toBe(false);
  });

  it('does not flash isColleague while owner workspace is loading, and requires can_write === true for colleagues', () => {
    state.tier = 'internal';
    state.isInternal = true;
    state.isAdmin = false;
    state.isExternal = false;
    state.canActAsOwner = true;
    state.status = 'ready';
    state.isConfirming = false;

    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-me', email: 'me@test' });
    const loadingOwn = renderHook(() => useColleagueWorkspace('ws-loading', undefined), {
      wrapper: wrap(qc),
    });
    expect(loadingOwn.result.current.isColleague).toBe(false);
    expect(loadingOwn.result.current.isUnavailable).toBe(true);

    // Colleague workspace without explicit `can_write === true` stays unavailable.
    const colleagueNoFlag = renderHook(
      () => useColleagueWorkspace('ws-col', { user_id: 'u-other', name: 'Col WS' }),
      { wrapper: wrap(qc) },
    );
    expect(colleagueNoFlag.result.current.isColleague).toBe(true);
    expect(colleagueNoFlag.result.current.isUnavailable).toBe(true);

    const colleagueWritable = renderHook(
      () => useColleagueWorkspace('ws-col-ok', { user_id: 'u-other', name: 'Col WS', can_write: true }),
      { wrapper: wrap(qc) },
    );
    expect(colleagueWritable.result.current.isColleague).toBe(true);
    expect(colleagueWritable.result.current.isUnavailable).toBe(false);
    expect(colleagueWritable.result.current.canComment).toBe(true);
  });

  it('lets workspace owner save model in a multi-sender thread (thread.shared = true) while keeping colleague local-only', () => {
    state.tier = 'internal';
    state.isInternal = true;
    state.isAdmin = false;
    state.isExternal = false;
    state.canActAsOwner = true;
    state.status = 'ready';
    state.isConfirming = false;

    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.features.list(), { features: [] });
    qc.setQueryData(queryKeys.workspaces.detail('ws-own'), {
      workspace_id: 'ws-own',
      user_id: 'u-owner',
      name: 'Owner WS',
      can_write: true,
    });
    const multiSenderThread = {
      thread_id: 'th-multi',
      workspace_id: 'ws-own',
      workspace_owner_id: 'u-owner',
      shared: { shared_with_workspace: false },
    } as unknown as Thread;

    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-owner', email: 'owner@test' });
    const ownerAccess = renderHook(
      () => useThreadWriteAccess({ workspaceId: 'ws-own', liveThreadId: 'th-multi', thread: multiSenderThread }),
      { wrapper: wrap(qc) },
    );
    expect(ownerAccess.result.current.status).toBe('writable');

    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-colleague', email: 'col@test' });
    const colleagueAccess = renderHook(
      () => useThreadWriteAccess({ workspaceId: 'ws-own', liveThreadId: 'th-multi', thread: multiSenderThread }),
      { wrapper: wrap(qc) },
    );
    expect(colleagueAccess.result.current.status).toBe('shared');
  });

  it('resolveNavWorkspacePermissions stays fail-closed when workspace has owner and currentUserId is null', () => {
    expect(
      resolveNavWorkspacePermissions(
        { workspace_id: 'ws-1', user_id: 'u-owner', name: 'WS', is_home: false } as never,
        { currentUserId: null, callerTier: 'internal' },
      ),
    ).toEqual({
      isColleagueWorkspace: false,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: false,
    });
  });

  it('prefers workspace detail owner over team list membership for isColleague', () => {
    state.tier = 'internal';
    state.isInternal = true;
    state.isAdmin = false;
    state.isExternal = false;
    state.canActAsOwner = true;
    state.status = 'ready';
    state.isConfirming = false;

    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-owner', email: 'owner@test' });
    // Stale team cache lists ws-own under a colleague.
    qc.setQueryData(queryKeys.workspaces.team(), {
      members: [
        {
          user_id: 'u-other',
          email: 'other@test',
          display_name: 'Other',
          workspaces: [{ workspace_id: 'ws-own', user_id: 'u-other', name: 'WS', shared: true }],
        },
      ],
    });
    const { result } = renderHook(
      () => useColleagueWorkspace('ws-own', { user_id: 'u-owner', name: 'WS', can_write: true }),
      { wrapper: wrap(qc) },
    );
    expect(result.current.isColleague).toBe(false);
    expect(result.current.isUnavailable).toBe(false);
  });

  it('keeps subagents read-only for colleagues on an existing thread and never sends local override', async () => {
    state.tier = 'internal';
    state.isInternal = true;
    state.isAdmin = false;
    state.isExternal = false;
    state.canActAsOwner = true;
    state.status = 'ready';
    state.isConfirming = false;

    const qc = createTestQueryClient();
    qc.setQueryData(queryKeys.user.me(), { user_id: 'u-colleague', email: 'col@test' });
    qc.setQueryData(queryKeys.user.preferences(), {});
    qc.setQueryData(queryKeys.features.list(), { features: [] });
    qc.setQueryData(queryKeys.workspaces.detail('ws-owner'), {
      workspace_id: 'ws-owner',
      user_id: 'u-owner',
      name: 'Owner WS',
      can_write: true,
    });
    qc.setQueryData(queryKeys.threads.detail('th-existing'), {
      thread_id: 'th-existing',
      workspace_id: 'ws-owner',
      workspace_owner_id: 'u-owner',
      subagents_allowed: false,
    });
    const { result } = renderHook(
      () => useThreadSubagents({ threadId: 'th-existing', workspaceId: 'ws-owner' }),
      { wrapper: wrap(qc) },
    );
    expect(result.current.readOnly).toBe(true);
    expect(result.current.allowed).toBe(false);
    const saved = await result.current.setAllowed(true);
    expect(saved).toBe(false);
    expect(result.current.allowed).toBe(false);
    expect(result.current.toSend).toBeUndefined();
  });
});
