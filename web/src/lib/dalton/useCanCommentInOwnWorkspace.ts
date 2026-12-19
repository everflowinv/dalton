import { useEffect, useMemo } from 'react';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import type { ArtifactVersionView } from '@/pages/ChatAgent/components/filePanel/useArtifactVersionView';
import type { CommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';
import type { CommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';

export interface CanCommentInOwnWorkspaceOptions {
  /** Workspace belongs to a colleague rather than the caller. */
  isColleague?: boolean;
  /** Explicit caller tier when already resolved by a parent (e.g. FilePanel prop). */
  callerTier?: string | null;
  /** Surface-level read-only constraints (shared link, read-only panel/thread, missing workspace). */
  readOnly?: boolean;
  /** Require the deployment's artifact-comments switch to be enabled (used by charts). */
  requireCommentsSwitch?: boolean;
}

/**
 * Single frontend gate for whether the caller may comment in the current
 * workspace: internal/admin and external members may comment in their own
 * workspace once identity is confirmed, never in a colleague/shared workspace
 * or on a read-only surface.
 */
export function useCanCommentInOwnWorkspace(
  options: CanCommentInOwnWorkspaceOptions = {},
): boolean {
  const {
    isColleague = false,
    callerTier = null,
    readOnly = false,
    requireCommentsSwitch = false,
  } = options;
  const { artifactCommentsEnabled } = useCapabilities({ enabled: requireCommentsSwitch });
  const identity = useCallerIdentity({ enabled: callerTier == null });

  if (isColleague || readOnly) return false;
  if (requireCommentsSwitch && artifactCommentsEnabled === false) return false;
  if (callerTier != null) {
    return callerTier === 'admin' || callerTier === 'internal' || callerTier === 'external';
  }
  return (identity.canActAsOwner || identity.isExternal) && !identity.isConfirming;
}

/**
 * Match FilePanel's behavior when deployment artifact comments are off:
 * keep the comment surface read-only (with historical delete cleanup) and
 * exit comment mode instead of switching to a separate viewer branch.
 */
export function useDaltonCommentSurface(ui: CommentUi): CommentSurface {
  const { artifactCommentsEnabled } = useCapabilities();
  const enabled = artifactCommentsEnabled !== false;
  const { modeTab, setMode } = ui;
  useEffect(() => {
    if (!enabled && modeTab) setMode(modeTab, false);
  }, [enabled, modeTab, setMode]);
  return useMemo<CommentSurface>(
    () => (enabled ? {} : { readOnly: true, allowCleanup: true }),
    [enabled],
  );
}

/**
 * Strip any URL-selected published version for callers that do not have
 * version-picker privileges (e.g. external members opening `/a/<code>?v=N`),
 * so `ArtifactFrames` renders the live file instead of a published snapshot.
 */
export function toLiveOnlyVersionView(
  versionView: ArtifactVersionView,
  allowVersions: boolean,
): ArtifactVersionView {
  if (allowVersions || versionView.version === null) return versionView;
  return {
    ...versionView,
    version: null,
    entry: null,
    missing: false,
    failed: false,
    updatedTo: null,
  };
}

export interface OwnerArtifactAccess {
  /** Comment tools and the commentable frame. */
  canComment: boolean;
  /** Read-only surface while deployment artifact comments are off. */
  commentSurface: CommentSurface;
  /** Version picker (internal/admin only). */
  canShowVersionPicker: boolean;
  /** The version view the frame renders: live-only for callers without the picker. */
  versionView: ArtifactVersionView;
  /** Publish entry (internal/admin only) and whether it is disabled while identity settles. */
  canShowPublish: boolean;
  publishDisabled: boolean;
}

/**
 * Everything the `/a/<code>` owner page decides per caller: external members
 * comment on the live file in their own workspace, while versions and
 * publishing stay with internal/admin members.
 */
export function useOwnerArtifactAccess(ui: CommentUi, versionView: ArtifactVersionView): OwnerArtifactAccess {
  const identity = useCallerIdentity();
  const canComment = useCanCommentInOwnWorkspace();
  const commentSurface = useDaltonCommentSurface(ui);
  const canShowVersionPicker = identity.canActAsOwner && !identity.isConfirming;
  return {
    canComment,
    commentSurface,
    canShowVersionPicker,
    versionView: toLiveOnlyVersionView(versionView, canShowVersionPicker),
    canShowPublish: identity.canActAsOwner,
    publishDisabled: identity.status !== 'ready' || identity.isConfirming,
  };
}
