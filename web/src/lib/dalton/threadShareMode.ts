import { useQuery } from '@tanstack/react-query';
import { useUser } from '@/hooks/useUser';
import { threadDetailQuery } from '@/pages/ChatAgent/utils/threadQueries';

/**
 * What a member may do with a conversation in the share panel. `full`: their
 * own, in their own workspace. `knowledge`: they started it in a colleague's
 * workspace, or a colleague started it in theirs, so they may publish it to
 * the knowledge base but not hand out links to it. `none`: neither is theirs.
 */
export type ThreadShareMode = 'full' | 'knowledge' | 'none';

/** Undefined until both the viewer and the workspace's owner are known. */
export function threadShareMode(
  viewerId: string | null | undefined,
  thread: { thread_user_id?: string | null; workspace_owner_id?: string | null } | null | undefined,
): ThreadShareMode | undefined {
  const workspaceOwner = thread?.workspace_owner_id;
  if (!viewerId || !workspaceOwner) return undefined;
  const ownsWorkspace = workspaceOwner === viewerId;
  const startedIt = (thread.thread_user_id ?? workspaceOwner) === viewerId;
  if (ownsWorkspace && startedIt) return 'full';
  return ownsWorkspace || startedIt ? 'knowledge' : 'none';
}

export function useThreadShareMode(threadId: string | null | undefined): { mode: ThreadShareMode | undefined; loading: boolean } {
  const enabled = !!threadId && threadId !== '__default__';
  const { user, isLoading } = useUser({ enabled });
  const thread = useQuery({ ...threadDetailQuery(threadId ?? ''), enabled });
  return { mode: threadShareMode(user?.user_id, thread.data), loading: enabled && (isLoading || thread.isLoading) };
}
