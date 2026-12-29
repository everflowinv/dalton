import { useMemo } from 'react';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useSharedWorkspaceIds } from '@/hooks/useSharedWorkspaces';
import { useColleagueWorkspace } from '@/pages/ChatAgent/components/dalton/TeamSharing';
import { usePaletteAccess } from './paletteAccess';

function useWithColleagues(workspaceId: string | null | undefined): ReturnType<typeof useSharedWorkspaceIds> {
  const shared = useSharedWorkspaceIds();
  const { teamWorkspaceById, permissionsLoading, teamUnread } = usePaletteAccess();
  // The open workspace's own record names its owner before the cached list has it.
  const { isColleague } = useColleagueWorkspace(workspaceId);
  const known = new Set(teamWorkspaceById.keys());
  if (isColleague && workspaceId) known.add(workspaceId);
  // The set is built on each render; its ids are what the memo can hold on to.
  const colleagues = [...known].sort().join(' ');
  const ids = useMemo(
    () => (shared.ids && !teamUnread ? new Set([...shared.ids, ...colleagues.split(' ').filter(Boolean)]) : undefined),
    [shared.ids, teamUnread, colleagues],
  );
  return { ids, pending: shared.pending || permissionsLoading };
}

/**
 * Upstream's shared workspaces plus those colleagues opened to the caller, for
 * the composer's `@` menu: either kind lists only its own threads and no bots.
 * Unknown while either list is unread or has failed, so the menu keeps to the
 * workspace it is in. The caller's own workspaces stay personal even when
 * colleagues can open them, or their threads would drop out of every other menu.
 * A deployment with no sign-in has no colleagues, so it reads upstream's alone.
 */
export function useMentionSharedIds(workspaceId: string | null | undefined): ReturnType<typeof useSharedWorkspaceIds> {
  // The sign-in mode is read before the first render (`main.tsx`), so the branch is the same on every one.
  // eslint-disable-next-line react-hooks/rules-of-hooks
  return isDaltonAuth ? useWithColleagues(workspaceId) : useSharedWorkspaceIds();
}
