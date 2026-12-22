import { useArtifactStatus, useOwnedArtifact } from '@/hooks/useArtifact';
import { targetFor } from '@/lib/artifactTarget';
import { useWorkspaceFolders } from '../contexts/WorkspaceContext';
import { basename } from '../utils/fileRefResolver';
import { WorkspacePublishReview } from '@/components/dalton/WorkspacePublishReview'; // DALTON-HOOK(monitors)
import { PublishFrame } from './PublishReview';
import { usePageScout } from './viewers/html/usePageScout';

interface PublishDialogProps {
  open: boolean;
  workspaceId: string;
  /** Any spelling the panel holds; the record's `path` is canonical. */
  path: string;
  onClose: () => void;
  /**
   * DALTON-HOOK(external-share-guard): an external member may only stop a
   * link they already made public — no publish, no keep-updated, no review
   * list. Unshared files never open this mode (the entry is hidden), so the
   * dialog shows the link, where it stands, and the one action.
   */
  unshareOnly?: boolean;
}

/**
 * Publish a workspace file: share its `/a/<code>` link and cut a version. The
 * chat and the owner's comments are never part of it.
 */
// DALTON-HOOK(external-share-guard): unshareOnly mode — stop a public link, never start one
export default function PublishDialog({ open, workspaceId, path, onClose, unshareOnly = false }: PublishDialogProps) {
  return (
    <PublishFrame open={open} onClose={onClose}>
      {(onBusy) => (
        <WorkspaceReview
          open={open}
          workspaceId={workspaceId}
          path={path}
          unshareOnly={unshareOnly}
          onBusy={onBusy}
          onClose={onClose}
        />
      )}
    </PublishFrame>
  );
}

function WorkspaceReview({ open, workspaceId, path, unshareOnly = false, onBusy, onClose }: {
  // DALTON-HOOK(external-share-guard): drive open/visibility/focus revalidation in useCallerIdentity
  open: boolean;
  workspaceId: string;
  path: string;
  /** DALTON-HOOK(external-share-guard): stop-only mode, see the props above. */
  unshareOnly?: boolean;
  onBusy: (busy: boolean) => void;
  onClose: () => void;
}) {
  const root = useWorkspaceFolders()?.rootDir;
  // A file never recorded has no status to review, so this makes its private record.
  const owned = useOwnedArtifact(workspaceId, targetFor('file', path, root));
  // DALTON-HOOK(external-share-guard): stop-only mode reviews nothing, so it
  // neither runs the page scout nor reads the status.
  const scout = usePageScout(workspaceId, unshareOnly ? null : (owned.record?.path ?? null));
  // Read once before the scout loads the page, naming the code it will run,
  // and again once it has heard the page out.
  const statusQuery = useArtifactStatus(owned.record, { always: true, report: true, enabled: !unshareOnly && scout.reads });
  scout.follow(statusQuery.data?.page_sha256);
  return (
    <WorkspacePublishReview // DALTON-HOOK(monitors): workspace publishing uses Dalton 4-tier monitor/document review
      open={open}
      owned={owned}
      statusQuery={statusQuery}
      scout={scout}
      workspaceId={workspaceId}
      name={owned.record?.name ?? basename(path)}
      unshareOnly={unshareOnly}
      onBusy={onBusy}
      onClose={onClose}
    />
  );
}
