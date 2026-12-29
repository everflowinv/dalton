import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useUser } from '@/hooks/useUser';
import { useWorkspace } from '@/hooks/useWorkspace';
import {
  isPaletteThreadAskBlocked,
  resolveNavWorkspacePermissions,
  useNavAccessContext,
} from '@/lib/dalton/navPermissions';
import { useColleagueWorkspace, useTeamWorkspaces } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import type { Workspace } from '@/types/api';

/**
 * Subscribe to unified caller identity and team workspaces so palette and
 * desktop menu permissions stay reactive instead of reading a stale cache snapshot.
 */
export function usePaletteAccess() {
  const identity = useCallerIdentity();
  const { hasCapability } = useCapabilities();
  const colleagueSharingEnabled = hasCapability('colleague_sharing');
  const { user: currentUser, isLoading: userLoading } = useUser({ enabled: isDaltonAuth });
  const {
    data: teamData,
    isPending: teamPending,
    isLoading: teamLoading,
    isFetching: teamFetching,
    isError: teamFailed,
  } = useTeamWorkspaces(isDaltonAuth);
  const currentUserId = isDaltonAuth ? (currentUser?.user_id ?? null) : undefined;
  // Source caller tier from useCallerIdentity instead of /workspaces/team.
  const callerTier = identity.isPlatform
    ? undefined
    : identity.status === 'ready'
      ? identity.tier
      : 'unknown';
  const access = useNavAccessContext(currentUserId, callerTier);
  const teamQueryActive =
    !identity.isPlatform &&
    (isDaltonAuth || identity.isMultiUserAuth) &&
    identity.isInternal &&
    colleagueSharingEnabled;
  const permissionsLoading =
    !identity.isPlatform &&
    Boolean(
      identity.status === 'loading' ||
        (isDaltonAuth && userLoading) ||
        (teamQueryActive && (teamPending || teamLoading || (!teamData && teamFetching))),
    );

  // Whether colleagues' workspaces may be missing from the map: a failed read is not an empty list.
  const teamUnread =
    permissionsLoading ||
    (isDaltonAuth && !identity.isPlatform && identity.status !== 'ready') ||
    (teamQueryActive && (teamFailed || !teamData));

  const teamWorkspaceById = new Map<string, Workspace>();
  // Do not surface colleague workspaces while loading, for external/unknown members,
  // or when colleague_sharing is off.
  if (!permissionsLoading && identity.isInternal && colleagueSharingEnabled) {
    for (const member of teamData?.members ?? []) {
      if (currentUser?.user_id && member.user_id === currentUser.user_id) continue;
      for (const ws of member.workspaces) {
        if (!teamWorkspaceById.has(ws.workspace_id)) {
          teamWorkspaceById.set(ws.workspace_id, {
            workspace_id: ws.workspace_id,
            user_id: member.user_id,
            name: ws.name,
            description: ws.description ?? undefined,
            status: (ws.status as Workspace['status']) ?? 'stopped',
            is_home: Boolean(ws.is_home),
            can_write: ws.shared === true, // the team list returns shared workspaces only
            created_at: ws.created_at ?? '',
            updated_at: ws.updated_at ?? '',
          } as unknown as Workspace);
        }
      }
    }
  }
  return { access, permissionsLoading, teamUnread, teamWorkspaceById };
}

/** Whether the palette's Ask row may ask `place`, or start new work when there is none. */
export function usePaletteAskAllowed(
  place: Parameters<typeof isPaletteThreadAskBlocked>[0],
  newWork: { workspaceId?: string | null; canStartThread: boolean },
): boolean {
  const { access } = usePaletteAccess();
  const target = useColleagueWorkspace(place?.workspaceId ?? newWork.workspaceId ?? null);
  if (isDaltonAuth && isPaletteThreadAskBlocked(place, target, access, true)) return false;
  return place ? true : newWork.canStartThread;
}

/** Merge Dalton colleague workspaces into the user's own workspace lookup map. */
export function mergeTeamWorkspaces(
  workspaces: readonly Workspace[],
  teamWorkspaceById: ReadonlyMap<string, Workspace>,
): Map<string, Workspace> {
  const byId = new Map<string, Workspace>();
  for (const [id, ws] of teamWorkspaceById) byId.set(id, ws);
  for (const ws of workspaces) byId.set(ws.workspace_id, ws);
  return byId;
}

/**
 * Resolve the active workspace (merging live detail when viewing it) and
 * whether the caller may create a new thread there. Shared by Command Palette
 * and desktop menu commands via `newWork.ts`.
 */
export function usePlaceCreateAccess(
  workspaceId: string | undefined,
  currentWorkspaceId: string | null | undefined,
  byId: ReadonlyMap<string, Workspace>,
  pending: boolean,
): { workspace: Workspace | undefined; canStartThread: boolean } {
  const { access, permissionsLoading } = usePaletteAccess();
  const {
    data: currentWsDetail,
    isPending: currentWsPending,
    isLoading: currentWsLoading,
  } = useWorkspace(currentWorkspaceId);
  const cachedWs = workspaceId ? byId.get(workspaceId) : undefined;
  const workspace =
    workspaceId && workspaceId === currentWorkspaceId && currentWsDetail
      ? ({ ...cachedWs, ...currentWsDetail } as Workspace)
      : cachedWs;
  const detailPending = Boolean(
    isDaltonAuth &&
      currentWorkspaceId &&
      !workspace &&
      (currentWsPending || currentWsLoading),
  );
  const blockedByPermissions = permissionsLoading || detailPending;
  const placePerms = workspace ? resolveNavWorkspacePermissions(workspace, access) : null;
  const canStartThread = blockedByPermissions
    ? false
    : pending || (!!workspaceId && (placePerms ? placePerms.canCreateThread : !isDaltonAuth));
  return { workspace, canStartThread };
}
