import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Loader } from '@/components/ui/loader';
import { ModalShell } from '@/components/ui/ModalShell';
import { toast } from '@/components/ui/use-toast';
import { queryKeys } from '@/lib/queryKeys';
import { invalidateMachineStorage } from '@/pages/ChatAgent/hooks/useComputers';
import { patchComputerStatusInCaches } from '@/pages/ChatAgent/utils/warmWorkspace';
import {
  archiveComputerWithSnapshot,
  getComputerArchivePreview,
} from '@/lib/dalton/computerArchiveApi';
import {
  apiErrorObject,
  apiErrorStatus,
  archiveWorkspaceWithSnapshot,
  formatApiErrorDetail,
  getWorkspaceArchivePreview,
  type ArchivePreviewResponse,
} from '@/pages/ChatAgent/utils/api';
import { denialMessage } from '@/pages/ChatAgent/utils/denialMessage';

export interface ComputerArchiveModalProps {
  computerId: string;
  workspaceId?: string;
  onClose: () => void;
}

/**
 * Whole-computer archive confirmation dialog (`DALTON-HOOK(cos-settings-tools)`).
 *
 * Fetches the live list of affected workspaces on the computer, presents them
 * for confirmation, submits the snapshot fence (`expected_computer_id` +
 * `expected_workspaces`), and automatically refreshes the preview on 409
 * `scope_changed`.
 */
export default function ComputerArchiveModal({
  computerId,
  workspaceId,
  onClose,
}: ComputerArchiveModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const titleId = useId();
  const previewReqRef = useRef(0);

  const [preview, setPreview] = useState<ArchivePreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [expanded, setExpanded] = useState(false);

  const loadPreview = useCallback(
    async (preserveError = false) => {
      const reqId = ++previewReqRef.current;
      setPreview(null);
      setPreviewLoading(true);
      if (!preserveError) setError(null);
      try {
        const data = workspaceId
          ? await getWorkspaceArchivePreview(workspaceId)
          : await getComputerArchivePreview(computerId);
        if (reqId !== previewReqRef.current) return;
        setPreview(data);
      } catch (err) {
        if (reqId !== previewReqRef.current) return;
        setError(formatApiErrorDetail(err) || t('computers:computer.overview.archiveDialog.loadFailed'));
      } finally {
        if (reqId === previewReqRef.current) setPreviewLoading(false);
      }
    },
    [computerId, workspaceId, t],
  );

  useEffect(() => {
    let active = true;
    void Promise.resolve().then(() => {
      if (active) void loadPreview();
    });
    return () => {
      active = false;
    };
  }, [loadPreview]);

  function handleClose() {
    if (submitting) return;
    setError(null);
    onClose();
  }

  async function handleConfirm() {
    if (!preview || submitting) return;
    setSubmitting(true);
    setError(null);
    const snapshot = {
      expected_computer_id: preview.computer_id,
      expected_workspaces: preview.expected_workspaces,
    };
    try {
      if (workspaceId) {
        await archiveWorkspaceWithSnapshot(workspaceId, snapshot);
      } else {
        await archiveComputerWithSnapshot(computerId, snapshot);
      }
      toast({ title: t('computers:computer.overview.state.archived') });
      patchComputerStatusInCaches(queryClient, computerId, 'stopped');
      void queryClient.invalidateQueries({ queryKey: queryKeys.workspaces.all });
      invalidateMachineStorage(queryClient, computerId);
      onClose();
    } catch (err) {
      const status = apiErrorStatus(err);
      const detailObj = apiErrorObject(err);
      if (status === 409 && detailObj?.code === 'scope_changed') {
        setError(t('computers:computer.overview.archiveDialog.scopeChanged'));
        void loadPreview(true);
      } else {
        setError(denialMessage(err, t));
      }
    } finally {
      setSubmitting(false);
    }
  }

  const visibleWorkspaces = (preview?.expected_workspaces ?? []).filter((w) => !w.is_stand_in);
  const shownWorkspaces = expanded ? visibleWorkspaces : visibleWorkspaces.slice(0, 5);
  const hasMore = visibleWorkspaces.length > 5;

  return (
    <ModalShell
      labelId={titleId}
      title={t('computers:computer.overview.archiveDialog.title')}
      onClose={handleClose}
      closeDisabled={submitting}
      width="narrow"
      density="form"
      stacked
      footer={(
        <div className="flex flex-wrap items-center justify-end gap-2">
          <Button
            type="button"
            variant="ghost"
            onClick={handleClose}
            disabled={submitting}
            className="min-h-9"
          >
            {t('computers:computer.overview.archiveDialog.cancel')}
          </Button>
          <Button
            type="button"
            onClick={handleConfirm}
            disabled={submitting || previewLoading || !preview}
            aria-busy={submitting}
            className="min-h-9"
          >
            {submitting
              ? t('computers:computer.overview.archiveDialog.archiving')
              : t('computers:computer.overview.archiveDialog.confirm')}
          </Button>
        </div>
      )}
    >
      <p className="text-sm" style={{ color: 'var(--color-text-secondary)' }}>
        {t('computers:computer.overview.archiveDialog.description')}
      </p>
      {previewLoading && !preview && (
        <p className="flex items-center gap-2 text-sm" style={{ color: 'var(--color-text-tertiary)' }}>
          <Loader size={12} style={{ color: 'var(--color-accent-primary)' }} />
          {t('computers:computer.overview.archiveDialog.loading')}
        </p>
      )}
      {preview && (
        <div className="flex flex-col gap-2 text-sm min-w-0">
          <div className="break-words min-w-0" style={{ color: 'var(--color-text-primary)' }}>
            <span className="font-medium">{t('computers:computer.overview.archiveDialog.computerLabel')}</span>{' '}
            <span>{preview.computer_name || preview.computer_id}</span>
          </div>
          <div className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
            {t('computers:computer.overview.archiveDialog.affectedTitle', { count: visibleWorkspaces.length })}
          </div>
          {visibleWorkspaces.length > 0 && (
            <ul
              className="flex flex-col gap-1 rounded-md border px-3 py-2 text-xs min-w-0"
              style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-text-primary)' }}
            >
              {shownWorkspaces.map((ws) => (
                <li key={ws.workspace_id} className="flex items-center justify-between gap-2 min-w-0">
                  <span className="break-words min-w-0 font-medium">{ws.name || ws.workspace_id}</span>
                  {ws.status && (
                    <span className="shrink-0" style={{ color: 'var(--color-text-tertiary)' }}>
                      {ws.status}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
          {hasMore && (
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              className="tap-target self-start text-xs underline"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              {expanded
                ? t('computers:computer.overview.archiveDialog.collapseWorkspaces')
                : t('computers:computer.overview.archiveDialog.expandWorkspaces', { count: visibleWorkspaces.length })}
            </button>
          )}
        </div>
      )}
      {error && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm" role="alert" style={{ color: 'var(--color-icon-danger, var(--color-loss))' }}>
            {error}
          </p>
          {!preview && !previewLoading && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void loadPreview()}
              className="min-h-9 shrink-0"
            >
              {t('common.retry')}
            </Button>
          )}
        </div>
      )}
    </ModalShell>
  );
}
