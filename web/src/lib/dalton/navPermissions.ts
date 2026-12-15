import { useContext } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { isHomeWorkspace } from '@/lib/homeWorkspace';
import type { User } from '@/types/api';
import type { TeamWorkspacesResponse } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import type { NavWorkspace } from '@/pages/ChatAgent/hooks/useNavigationData';
import type { ThreadEntry } from '@/pages/ChatAgent/components/navThreadRow';

export interface NavAccessContext {
  currentUserId?: string | null;
  callerTier?: 'admin' | 'internal' | 'external' | string | null;
  colleagueDispatchEnabled?: boolean;
  teamMembers?: Array<{
    user_id: string;
    workspaces: Array<{
      workspace_id: string;
      web_access?: string | null;
      access?: string | null;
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
  isDispatcherOwnThread: boolean;
  isIsolatedExternal: boolean;
  canMutateThread: boolean;
  canShareThread: boolean;
  canCopyOrOpen: boolean;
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
  const currentUserId = ctx?.currentUserId ?? null;
  const callerTier = ctx?.callerTier ?? null;
  const effectiveAccess =
    ((ws as Record<string, unknown>).effective_web_access as string | null | undefined) ?? null;

  let matchedTeamWs: { workspace_id: string; web_access?: string | null; access?: string | null } | undefined;
  for (const member of ctx?.teamMembers ?? []) {
    if (currentUserId && member.user_id === currentUserId) continue;
    const found = member.workspaces.find((item) => item.workspace_id === wsId);
    if (found) {
      matchedTeamWs = found;
      break;
    }
  }

  const isColleagueWorkspace = Boolean(
    (effectiveAccess && effectiveAccess !== 'owner') ||
      (wsOwnerId && currentUserId && wsOwnerId !== currentUserId) ||
      matchedTeamWs,
  );
  // Treat unknown caller tier fail-closed alongside external on colleague workspaces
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
  if (isColleagueWorkspace) {
    const rawAccess =
      (effectiveAccess === 'rw' || effectiveAccess === 'ro' || effectiveAccess === 'thread_only'
        ? effectiveAccess
        : null) ??
      matchedTeamWs?.web_access ??
      matchedTeamWs?.access ??
      'ro';
    const dispatchEnabled = Boolean(
      ((ws as Record<string, unknown>).colleague_dispatch_enabled as boolean | null | undefined) ??
        ctx?.colleagueDispatchEnabled ??
        false,
    );
    return {
      isColleagueWorkspace: true,
      isIsolatedExternal: false,
      canManageWorkspace: false,
      canCreateThread: Boolean(dispatchEnabled && rawAccess === 'rw'),
    };
  }
  return {
    isColleagueWorkspace: false,
    isIsolatedExternal: false,
    canManageWorkspace: !isHomeWorkspace(ws as NavWorkspace),
    canCreateThread: true,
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
  const isForeignThread = Boolean(
    (effectiveThreadOwnerId && currentUserId && effectiveThreadOwnerId !== currentUserId) ||
      (dispatchedByUserId && (!currentUserId || dispatchedByUserId !== currentUserId)) ||
      (!isColleagueWorkspace &&
        effectiveThreadOwnerId &&
        wsOwnerId &&
        effectiveThreadOwnerId !== wsOwnerId),
  );
  // Treat unknown caller tier fail-closed alongside external on colleague/foreign threads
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
      isDispatcherOwnThread: false,
      isIsolatedExternal: true,
      canMutateThread: false,
      canShareThread: false,
      canCopyOrOpen: false,
    };
  }
  const effectiveAccess =
    ((ws as Record<string, unknown> | null | undefined)?.effective_web_access as
      | string
      | null
      | undefined) ?? null;
  const isColleagueRo = effectiveAccess === 'ro' || effectiveAccess === 'thread_only';
  const isDispatcherOwnThread = Boolean(
    isColleagueWorkspace &&
      !isColleagueRo &&
      currentUserId &&
      ((threadUserId && threadUserId === currentUserId) ||
        (dispatchedByUserId && dispatchedByUserId === currentUserId)),
  );
  if (isColleagueWorkspace) {
    if (isDispatcherOwnThread) {
      return {
        isColleagueWorkspace: true,
        isForeignThread: false,
        isDispatcherOwnThread: true,
        isIsolatedExternal: false,
        canMutateThread: true,
        canShareThread: false,
        canCopyOrOpen: true,
      };
    }
    return {
      isColleagueWorkspace: true,
      isForeignThread: true,
      isDispatcherOwnThread: false,
      isIsolatedExternal: false,
      canMutateThread: false,
      canShareThread: false,
      canCopyOrOpen: true,
    };
  }
  if (isForeignThread) {
    return {
      isColleagueWorkspace: false,
      isForeignThread: true,
      isDispatcherOwnThread: false,
      isIsolatedExternal: false,
      canMutateThread: false,
      canShareThread: false,
      canCopyOrOpen: true,
    };
  }
  return {
    isColleagueWorkspace: false,
    isForeignThread: false,
    isDispatcherOwnThread: false,
    isIsolatedExternal: false,
    canMutateThread: true,
    // Unknown-tier callers stay fail-closed unless closing an existing share; external members may publicly share their own threads
    canShareThread: callerTier === 'unknown' ? Boolean(thread?.is_shared) : true,
    canCopyOrOpen: true,
  };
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
    colleagueDispatchEnabled: cachedTeam?.colleague_dispatch_enabled,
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
  return {
    effectivePinThread: threadPerms.canMutateThread ? callbacks.onPinThread : undefined,
    effectiveArchiveThread: threadPerms.canMutateThread ? callbacks.onArchiveThread : undefined,
    effectiveRenameThread: threadPerms.canMutateThread ? callbacks.onRenameThread : undefined,
    effectiveShareThread: threadPerms.canShareThread ? callbacks.onShareThread : undefined,
    effectiveDeleteThread: threadPerms.canMutateThread ? callbacks.onDeleteThread : undefined,
    canOpenMenu: threadPerms.canCopyOrOpen && !threadPerms.isIsolatedExternal,
    isIsolatedExternal: threadPerms.isIsolatedExternal,
  };
}
