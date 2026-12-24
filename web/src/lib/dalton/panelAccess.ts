import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useColleagueWorkspace } from '@/pages/ChatAgent/components/dalton/TeamSharing';

export interface DaltonPanelAccess {
  readOnly: boolean;
  teamReadOnly: boolean;
  singleFileMode: boolean;
  callerTier: string | null;
  pending: boolean;
}

export interface UseDaltonPanelAccessArgs {
  showsSibling: boolean;
  workspaceId: string;
  override: string | null;
  readOnly: boolean;
  isColleague: boolean;
  callerTier: string | null;
}

/**
 * Resolves Dalton's FilePanel access flags for the active workspace or an
 * opened sibling workspace.
 *
 * When viewing another workspace (`showsSibling`):
 * - While the target's ownership, or the source's on a cold load, is still
 *   being fetched, `pending` is `true` so `FilePanel`
 *   defers mounting `WorkspacePanel` until ownership settles.
 * - Once settled, access has exactly two states:
 *   - Full capability: source view is own/writable AND target is confirmed
 *     owned and writable (`!overrideWs.isColleague && !overrideWs.isUnavailable`).
 *   - Restricted: everything else (colleague even with `can_write: true`,
 *     revoked access, or query failure) → `readOnly: true, teamReadOnly: true, singleFileMode: true`.
 */
export function useDaltonPanelAccess({
  showsSibling,
  workspaceId,
  override,
  readOnly,
  isColleague,
  callerTier,
}: UseDaltonPanelAccessArgs): DaltonPanelAccess {
  const identity = useCallerIdentity();
  const effectiveCallerTier =
    callerTier !== undefined && callerTier !== null
      ? callerTier
      : identity.isPlatform
        ? null
        : identity.status === 'ready' && !identity.isConfirming
          ? identity.tier
          : 'unknown';
  const overrideWs = useColleagueWorkspace(showsSibling ? override : null);
  const sourceWs = useColleagueWorkspace(showsSibling ? workspaceId : null);

  if (showsSibling) {
    if (!isColleague && (sourceWs.isPending || (!readOnly && overrideWs.isPending))) {
      return {
        readOnly: true,
        teamReadOnly: false,
        singleFileMode: true,
        callerTier: effectiveCallerTier,
        pending: true,
      };
    }
    const fullAccess =
      !isColleague && !readOnly && !overrideWs.isColleague && !overrideWs.isUnavailable;
    return fullAccess
      ? {
          readOnly: false,
          teamReadOnly: false,
          singleFileMode: false,
          callerTier: effectiveCallerTier,
          pending: false,
        }
      : {
          readOnly: true,
          teamReadOnly: true,
          singleFileMode: true,
          callerTier: effectiveCallerTier,
          pending: false,
        };
  }

  return {
    readOnly,
    teamReadOnly: isColleague,
    singleFileMode: false,
    callerTier: effectiveCallerTier,
    pending: false,
  };
}

/**
 * Returns the workspace ID to pass to `useArtifactRecord` when reading an
 * existing published record without creating one (external/read-only non-mirror
 * panels). Returns `null` for owner, share, and colleague mirror panels.
 */
export function existingArtifactLookupWorkspaceId(
  workspaceId: string | null | undefined,
  access: { kind: string; mirror?: boolean },
): string | null | undefined {
  return access.kind === 'readOnly' && !access.mirror ? workspaceId : null;
}
