import { useContext } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { isHomeWorkspace } from '@/lib/homeWorkspace';
import { useCanPublishKnowledge } from '@/hooks/useKnowledge';
import { threadShareMode } from '@/lib/dalton/threadShareMode';
import type { User } from '@/types/api';
import type { TeamWorkspacesResponse } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import type { NavWorkspace } from '@/pages/ChatAgent/hooks/useNavigationData';
import type { ThreadEntry } from '@/pages/ChatAgent/components/navThreadRow';

export interface NavAccessContext {
  currentUserId?: string | null;
  callerTier?: 'admin' | 'internal' | 'external' | string | null;
  teamMembers?: Array<{
    user_id: string;
    workspaces: Array<{
      workspace_id: string;
    }>;
  }>;
}

export interface NavWorkspacePermissions {
  isColleagueWorkspace: boolean;
  isIsolatedExternal: boolean;
  canManageWorkspace: boolean;
  canCreateThread: boolean;
}

export interface NavThreadPermissions {
  isColleagueWorkspace: boolean;
  isForeignThread: boolean;
  isIsolatedExternal: boolean;
  canMutateThread: boolean;
  canShareThread: boolean;
  canCopyOrOpen: boolean;
}

/** Whether a resolved caller tier belongs to an internal team writer (internal or admin). */
export function isConfirmedTeamWriterTier(
  callerTier: string | null | undefined,
  isConfirming = false,
): boolean {
  return !isConfirming && (callerTier === 'internal' || callerTier === 'admin');
}

/**
 * Single rule for whether a caller may write in a colleague's workspace:
 * confirmed internal/admin caller AND workspace detail explicitly returned `can_write === true`.
 */
export function canWriteColleagueWorkspace({
  callerTier,
  canWrite,
  isConfirming = false,
}: {
  callerTier: string | null | undefined;
  canWrite: boolean | null | undefined;
  isConfirming?: boolean;
}): boolean {
  return isConfirmedTeamWriterTier(callerTier, isConfirming) && canWrite === true;
}

export function resolveNavWorkspacePermissions(
  ws: Partial<NavWorkspace> | null | undefined,
  ctx?: NavAccessContext,
): NavWorkspacePermissions {
  if (!ws) {
    return {
      isColleagueWorkspace: false,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: false,
    };
  }
  const wsId = ws.workspace_id ?? '';
  const wsOwnerId = ((ws as Record<string, unknown>).user_id as string | null | undefined) ?? null;
  const canWrite = (ws as Record<string, unknown>).can_write as boolean | null | undefined;
  const currentUserId = ctx?.currentUserId ?? null;
  const callerTier = ctx?.callerTier ?? null;

  let matchedTeamWs = false;
  for (const member of ctx?.teamMembers ?? []) {
    if (currentUserId && member.user_id === currentUserId) continue;
    if (member.workspaces.some((item) => item.workspace_id === wsId)) {
      matchedTeamWs = true;
      break;
    }
  }

  const isColleagueWorkspace = Boolean(
    (wsOwnerId && currentUserId && wsOwnerId !== currentUserId) || matchedTeamWs,
  );
  // Treat unknown caller tier fail-closed alongside external on colleague workspaces.
  const isIsolatedExternal = Boolean(
    (callerTier === 'external' || callerTier === 'unknown') && isColleagueWorkspace,
  );
  if (isIsolatedExternal) {
    return {
      isColleagueWorkspace: true,
      isIsolatedExternal: true,
      canManageWorkspace: false,
      canCreateThread: false,
    };
  }
  // When the workspace names an owner but currentUser has not loaded yet, stay fail-closed.
  if (wsOwnerId && !currentUserId) {
    return {
      isColleagueWorkspace,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: false,
    };
  }
  if (isColleagueWorkspace) {
    return {
      isColleagueWorkspace: true,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: canWriteColleagueWorkspace({ callerTier, canWrite }),
    };
  }
  return {
    isColleagueWorkspace: false,
    isIsolatedExternal: false,
    canManageWorkspace: !isHomeWorkspace(ws as NavWorkspace),
    canCreateThread: canWrite !== false,
  };
}

export function resolveNavThreadPermissions(
  thread: ThreadEntry | null | undefined,
  ws?: Partial<NavWorkspace> | null,
  ctx?: NavAccessContext,
): NavThreadPermissions {
  const wsId = (ws?.workspace_id ?? (thread?.workspace_id as string | undefined) ?? '') as string;
  const wsPerms = resolveNavWorkspacePermissions(ws ?? { workspace_id: wsId }, ctx);
  const threadUserId =
    ((thread?.thread_user_id as string | null | undefined) ??
      (thread?.user_id as string | null | undefined) ??
      null) ||
    null;
  const wsOwnerId =
    ((thread?.workspace_owner_id as string | null | undefined) ??
      ((ws as Record<string, unknown> | null | undefined)?.user_id as string | null | undefined) ??
      null) ||
    null;
  const rawDispatchedBy = (thread?.dispatched_by ??
    (thread?.metadata as Record<string, unknown> | undefined)?.dispatched_by) as
    | { user_id?: string | null }
    | null
    | undefined;
  const dispatchedByUserId = (rawDispatchedBy?.user_id ?? null) || null;
  const effectiveThreadOwnerId = threadUserId || dispatchedByUserId || null;
  const currentUserId = (ctx?.currentUserId ?? null) || null;
  const callerTier = (ctx?.callerTier ?? null) || null;

  const isColleagueWorkspace = Boolean(
    wsPerms.isColleagueWorkspace || (wsOwnerId && currentUserId && wsOwnerId !== currentUserId),
  );
  const isCreator = Boolean(
    currentUserId &&
      ((threadUserId && threadUserId === currentUserId) ||
        (dispatchedByUserId && dispatchedByUserId === currentUserId)),
  );
  const isForeignThread = Boolean(
    (effectiveThreadOwnerId && currentUserId && effectiveThreadOwnerId !== currentUserId) ||
      (dispatchedByUserId && (!currentUserId || dispatchedByUserId !== currentUserId)) ||
      (!isColleagueWorkspace &&
        effectiveThreadOwnerId &&
        wsOwnerId &&
        effectiveThreadOwnerId !== wsOwnerId),
  );
  // Treat unknown caller tier fail-closed alongside external on colleague/foreign threads.
  const isIsolatedExternal = Boolean(
    (callerTier === 'external' || callerTier === 'unknown') &&
      (isColleagueWorkspace ||
        isForeignThread ||
        (wsOwnerId && (!currentUserId || wsOwnerId !== currentUserId)) ||
        (effectiveThreadOwnerId && (!currentUserId || effectiveThreadOwnerId !== currentUserId))),
  );
  if (isIsolatedExternal) {
    return {
      isColleagueWorkspace,
      isForeignThread: true,
      isIsolatedExternal: true,
      canMutateThread: false,
      canShareThread: false,
      canCopyOrOpen: false,
    };
  }
  if (wsOwnerId && !currentUserId) {
    return {
      isColleagueWorkspace,
      isForeignThread,
      isIsolatedExternal: false,
      canMutateThread: false,
      canShareThread: false,
      canCopyOrOpen: true,
    };
  }
  const canWrite = (ws as Record<string, unknown> | null | undefined)?.can_write as
    | boolean
    | null
    | undefined;
  if (isColleagueWorkspace) {
    return {
      isColleagueWorkspace: true,
      isForeignThread: !isCreator,
      isIsolatedExternal: false,
      canMutateThread: isCreator && canWriteColleagueWorkspace({ callerTier, canWrite }),
      canShareThread: false,
      canCopyOrOpen: true,
    };
  }
  // Workspace owner may rename, archive, and delete any thread in their own workspace.
  return {
    isColleagueWorkspace: false,
    isForeignThread,
    isIsolatedExternal: false,
    canMutateThread: true,
    // Unknown-tier callers stay fail-closed unless closing an existing share; external members may publicly share their own threads.
    canShareThread: callerTier === 'unknown' ? Boolean(thread?.is_shared) : true,
    canCopyOrOpen: true,
  };
}

/**
 * Decide whether the Command Palette should hide place-scope (workspace or
 * thread) Ask for `place`, using the live `useColleagueWorkspace` state
 * (detail fetch + errors + identity confirmation).
 */
export function isPaletteThreadAskBlocked(
  place: { kind: string; threadId?: string; workspaceId?: string; ownerUserId?: string | null } | null | undefined,
  colleagueWs: { isUnavailable: boolean },
  access: NavAccessContext,
  daltonAuth: boolean,
): boolean {
  if (daltonAuth && colleagueWs.isUnavailable) return true;
  if (place?.kind !== 'thread' || !place.workspaceId) return false;
  const threadPerms = resolveNavThreadPermissions(
    { thread_id: place.threadId ?? '', workspace_id: place.workspaceId, user_id: place.ownerUserId },
    { workspace_id: place.workspaceId },
    access,
  );
  return threadPerms.isIsolatedExternal;
}

export function useNavAccessContext(
  currentUserIdProp?: string | null,
  callerTierProp?: string | null,
): NavAccessContext {
  const queryClient = useContext(QueryClientContext);
  const identity = useCallerIdentity();
  const cachedUser = queryClient?.getQueryData<User | { user?: User }>(queryKeys.user.me());
  const resolvedUser = (
    cachedUser && typeof cachedUser === 'object' && 'user' in cachedUser
      ? cachedUser.user
      : cachedUser
  ) as User | undefined;
  const cachedTeam = queryClient?.getQueryData<TeamWorkspacesResponse>(
    queryKeys.workspaces.team(),
  );
  const resolvedIdentityTier = identity.isPlatform
    ? null
    : identity.status === 'ready'
      ? identity.tier
      : 'unknown';
  return {
    currentUserId:
      currentUserIdProp !== undefined ? currentUserIdProp : (resolvedUser?.user_id ?? null),
    callerTier:
      callerTierProp !== undefined ? callerTierProp : resolvedIdentityTier,
    teamMembers: cachedTeam?.members,
  };
}

export interface NavThreadRowActionCallbacks<
  TPin,
  TArchive,
  TRename,
  TShare,
  TDelete,
> {
  onPinThread?: TPin;
  onArchiveThread?: TArchive;
  onRenameThread?: TRename;
  onShareThread?: TShare;
  onDeleteThread?: TDelete;
}

export interface EffectiveNavThreadRowActions<
  TPin,
  TArchive,
  TRename,
  TShare,
  TDelete,
> {
  effectivePinThread?: TPin;
  effectiveArchiveThread?: TArchive;
  effectiveRenameThread?: TRename;
  effectiveShareThread?: TShare;
  effectiveDeleteThread?: TDelete;
  canOpenMenu: boolean;
  isIsolatedExternal: boolean;
}

export function useNavThreadRowActions<
  TPin,
  TArchive,
  TRename,
  TShare,
  TDelete,
>(
  thread: ThreadEntry | null | undefined,
  ws: Partial<NavWorkspace> | null | undefined,
  currentUserId: string | null | undefined,
  callerTier: string | null | undefined,
  callbacks: NavThreadRowActionCallbacks<TPin, TArchive, TRename, TShare, TDelete>,
): EffectiveNavThreadRowActions<TPin, TArchive, TRename, TShare, TDelete> {
  const accessCtx = useNavAccessContext(currentUserId, callerTier);
  const threadPerms = resolveNavThreadPermissions(thread, ws, accessCtx);
  // A thread started in a colleague's workspace has the knowledge base as its only share.
  const knowledgeOnly = !threadPerms.isIsolatedExternal && threadShareMode(accessCtx.currentUserId, {
    thread_user_id: thread?.thread_user_id as string | null | undefined,
    workspace_owner_id: (thread?.workspace_owner_id ?? (ws as Record<string, unknown> | null | undefined)?.user_id) as string | null | undefined,
  }) === 'knowledge';
  const canPublish = useCanPublishKnowledge(knowledgeOnly);
  const canShare = knowledgeOnly ? canPublish : threadPerms.canShareThread;
  return {
    effectivePinThread: threadPerms.canMutateThread ? callbacks.onPinThread : undefined,
    effectiveArchiveThread: threadPerms.canMutateThread ? callbacks.onArchiveThread : undefined,
    effectiveRenameThread: threadPerms.canMutateThread ? callbacks.onRenameThread : undefined,
    effectiveShareThread: canShare ? callbacks.onShareThread : undefined,
    effectiveDeleteThread: threadPerms.canMutateThread ? callbacks.onDeleteThread : undefined,
    canOpenMenu: !threadPerms.isIsolatedExternal,
    isIsolatedExternal: threadPerms.isIsolatedExternal,
  };
}
