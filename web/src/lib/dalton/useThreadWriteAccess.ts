import { useQuery } from '@tanstack/react-query';
import { isDaltonBuild } from '@/config/brand';
import { isDaltonAuth } from '@/config/daltonAuth';
import { featuresQuery, isFeatureEnabled } from '@/hooks/useFeatures';
import { useSharedWorkspaces } from '@/hooks/useSharedWorkspaces';
import { useUser } from '@/hooks/useUser';
import { useWorkspace } from '@/hooks/useWorkspace';
import { useColleagueWorkspace } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import type { Thread } from '@/types/api';

export type ThreadWriteStatus = 'writable' | 'shared' | 'unresolved';

export interface ThreadWriteAccess {
  /** Whether PATCHing thread model/tuning is confirmed allowed, confirmed shared/foreign (send-with-message), or still unresolved. */
  status: ThreadWriteStatus;
  /** True when status is 'unresolved' because a required permission read failed. */
  isError: boolean;
}

interface UseThreadWriteAccessOptions {
  workspaceId: string | null | undefined;
  liveThreadId: string | null;
  thread: Thread | undefined;
  threadError?: boolean;
}

/**
 * Determine whether the current user may PATCH thread-level settings (model,
 * reasoning effort, fast mode) or must keep changes local and send them with
 * each message.
 *
 * Non-Dalton builds (`!isDaltonBuild`) preserve `origin/dalton/main`'s
 * `useSharedEntry(workspaceId)` semantics verbatim: confirmed shared threads
 * stay local without PATCH, loading defers, and personal / errored / disabled
 * reads save immediately (never gated on Dalton-only checks).
 *
 * Dalton builds (`isDaltonBuild`) additionally cover:
 * 1. `thread?.shared` directly from thread detail.
 * 2. Pending/failed `/features`, `/users/me`, or shared-list reads (unresolved).
 * 3. Dalton team sharing (`isDaltonAuth`), mirroring backend
 *    `require_thread_owner` (`COALESCE(t.user_id, w.user_id) === current_user_id`).
 */
export function useThreadWriteAccess({
  workspaceId,
  liveThreadId,
  thread,
  threadError = false,
}: UseThreadWriteAccessOptions): ThreadWriteAccess {
  const hasWorkspace = Boolean(workspaceId);

  const sharedWorkspaces = useSharedWorkspaces();
  const needDaltonUpstreamMeta = isDaltonBuild && hasWorkspace && !sharedWorkspaces.enabled;
  const features = useQuery({ ...featuresQuery, enabled: needDaltonUpstreamMeta });
  const needDaltonAuth = isDaltonBuild && isDaltonAuth && hasWorkspace;
  const { user: currentUser, isError: userError } = useUser({
    enabled: needDaltonUpstreamMeta || needDaltonAuth,
  });

  const { data: activeWorkspace, isError: workspaceError } = useWorkspace(
    needDaltonAuth ? workspaceId : null,
  );
  const colleagueWs = useColleagueWorkspace(
    needDaltonAuth ? workspaceId : null,
    activeWorkspace,
  );

  if (!isDaltonBuild) {
    if (!hasWorkspace || !sharedWorkspaces.enabled) {
      return { status: 'writable', isError: false };
    }
    if (sharedWorkspaces.isLoading && !sharedWorkspaces.data) {
      return { status: 'unresolved', isError: false };
    }
    const isShared = Boolean(
      sharedWorkspaces.data?.workspaces.some((e) => e.workspace.workspace_id === workspaceId),
    );
    return { status: isShared ? 'shared' : 'writable', isError: false };
  }

  // Confirmed shared directly from the thread detail (`thread.shared` is present
  // only on shared-workspace threads) — never depends on features/account/list.
  if (thread?.shared) {
    return { status: 'shared', isError: false };
  }

  if (!hasWorkspace) {
    return { status: 'writable', isError: false };
  }

  let upstreamStatus: ThreadWriteStatus = 'writable';
  let upstreamError = false;
  if (sharedWorkspaces.enabled) {
    if (sharedWorkspaces.data === undefined) {
      upstreamStatus = 'unresolved';
      upstreamError = sharedWorkspaces.isError;
    } else if (sharedWorkspaces.data.workspaces.some((e) => e.workspace.workspace_id === workspaceId)) {
      upstreamStatus = 'shared';
    }
  } else if (features.data === undefined) {
    upstreamStatus = 'unresolved';
    upstreamError = features.isError;
  } else if (isFeatureEnabled(features.data.features, 'shared_workspaces') && currentUser === null) {
    upstreamStatus = 'unresolved';
    upstreamError = userError;
  }

  let daltonStatus: ThreadWriteStatus = 'writable';
  let daltonError = false;
  if (needDaltonAuth) {
    const currentUserId = currentUser?.user_id ?? null;
    const workspaceOwnerId = thread?.workspace_owner_id ?? activeWorkspace?.user_id ?? null;

    const isConfirmedForeign = Boolean(
      workspaceOwnerId && currentUserId && workspaceOwnerId !== currentUserId,
    );

    if (isConfirmedForeign) {
      daltonStatus = 'shared';
    } else if (colleagueWs.isColleague) {
      // Colleague workspace whose owner/user hasn't finished loading, or access was lost.
      daltonStatus = colleagueWs.accessLost ? 'shared' : 'unresolved';
      daltonError = !colleagueWs.accessLost && (workspaceError || userError);
    } else if (liveThreadId && (!thread || !currentUserId)) {
      // Existing thread under Dalton team sharing: defer PATCH until ownership
      // is confirmed by workspace + user + thread detail reads.
      daltonStatus = 'unresolved';
      daltonError = threadError || (!currentUserId && userError);
    }
  }

  if (upstreamStatus === 'shared' || daltonStatus === 'shared') {
    return { status: 'shared', isError: false };
  }
  if (upstreamStatus === 'unresolved' || daltonStatus === 'unresolved') {
    return {
      status: 'unresolved',
      isError:
        (upstreamStatus === 'unresolved' && upstreamError)
        || (daltonStatus === 'unresolved' && daltonError),
    };
  }
  return { status: 'writable', isError: false };
}
