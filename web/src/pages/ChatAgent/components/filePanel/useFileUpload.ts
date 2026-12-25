import React, { useCallback, useRef, useState } from 'react';
// DALTON-HOOK(multi-file-upload): i18n drives the batch progress and
// failure-summary strings shown while a multi-file upload runs.
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { holdReload } from '@/lib/reloadHolds';
import { classifyUploadError } from '@/lib/partUpload';
import { uploadToWorkspace } from '../../utils/workspaceUpload';
import type { ComputerAway } from './useComputerAway';
import type { PanelWork, UploadBatchStatus } from './usePanelWork';
export type { UploadBatchStatus };

function uploadErrorMessage(err: unknown, file: globalThis.File, t: TFunction): string {
  const failure = classifyUploadError(err);
  switch (failure.kind) {
    case 'send':
      return t('filePanel:uploadSendFailed');
    // The server's 413 names its own limit; one without a detail came from
    // something in front of it, whose limit this page cannot know.
    case 'tooLarge':
      return t('filePanel:uploadTooLarge', { size: (file.size / (1024 * 1024)).toFixed(1) });
    case 'blocked':
      return t('filePanel:uploadBlocked');
    case 'challenged':
      return t('edgeBlock.challenge');
    case 'refused':
      if (failure.message) return failure.message;
      break;
  }
  return (err instanceof Error && err.message) || t('filePanel:uploadFailed');
}

/** Upload + drag-and-drop state for FilePanel (authenticated mode only —
 * upload has no ApiAdapter override; readOnly panels hide the affordances). */
export function useFileUpload({ workspaceId, work, onRefreshFiles, away }: {
  workspaceId: string;
  work: PanelWork;
  onRefreshFiles?: () => void;
  /** The workspace's computer, while it may be away. */
  away: ComputerAway;
}) {
  const { blockedReason, describe: describeAway } = away;
  const { t } = useTranslation();
  const { put, uploads, uploadBatches } = work;
  // DALTON-HOOK(multi-file-upload): per-workspace batch state lives in PanelWork so uploads continue across workspace switches
  const { uploadProgress, uploadStatus, uploadSaving, uploadError } = work.of(workspaceId);
  const setUploadError = useCallback((error: string | null) => put(workspaceId, { uploadError: error }), [put, workspaceId]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Drag-and-drop state
  const [isDragOver, setIsDragOver] = useState(false);
  const dragCounterRef = useRef(0);

  // DALTON-HOOK(multi-file-upload): files go up one at a time per workspace in
  // PanelWork so switching workspaces keeps the batch running and reports back
  // when returning; mid-run arrivals join the back of the queue and share one
  // reload hold for the entire batch.
  const handleUpload = useCallback(async (input: globalThis.File | globalThis.File[]) => {
    const isBatch = Array.isArray(input);
    const files = isBatch ? input : (input ? [input] : []);
    if (files.length === 0 || !workspaceId) return;
    if (blockedReason) {
      setUploadError(blockedReason);
      return;
    }
    const existing = uploadBatches.get(workspaceId);
    if (existing) {
      if (!isBatch) return;
      existing.isBatch = true;
      existing.queue.push(...files);
      put(workspaceId, (now) => ({
        uploadError: null,
        uploadStatus: now.uploadStatus
          ? { ...now.uploadStatus, total: existing.done + 1 + existing.queue.length }
          : null,
      }));
      return;
    }
    const batch = { queue: [...files], done: 0, aborted: false, isBatch };
    uploadBatches.set(workspaceId, batch);
    put(workspaceId, { uploadError: null });
    const failures: { name: string; reason: string }[] = [];
    let uploaded = 0;
    // DALTON-HOOK(multi-file-upload): hold stale-build reload across the entire
    // serial upload batch (including files enqueued mid-run), not just one file.
    const release = holdReload();
    try {
      while (batch.queue.length > 0) {
        const file = batch.queue.shift()!;
        const ctrl = new AbortController();
        uploads.set(workspaceId, ctrl);
        const done = uploaded + failures.length;
        batch.done = done;
        put(workspaceId, {
          uploadProgress: 0,
          uploadSaving: false,
          uploadStatus: {
            current: done + 1,
            total: done + batch.queue.length + 1,
            fileName: file.name,
            percent: 0,
          },
        });
        let landed = false;
        try {
          await uploadToWorkspace(workspaceId, file, {
            signal: ctrl.signal,
            onProgress: (progress) => {
              put(workspaceId, (now) => (progress.phase === 'saving'
                ? { uploadProgress: null, uploadSaving: true }
                // Parts the store did not get go again, and can be cancelled again.
                : {
                    uploadProgress: progress.percent,
                    uploadSaving: false,
                    uploadStatus: now.uploadStatus ? { ...now.uploadStatus, percent: progress.percent } : null,
                  }));
            },
          });
          landed = true;
        } catch (err: unknown) {
          if (ctrl.signal.aborted || batch.aborted) {
            batch.queue.length = 0;
            break;
          }
          console.error('[FilePanel] Upload failed:', err);
          failures.push({ name: file.name, reason: describeAway(err) ?? uploadErrorMessage(err, file, t) });
        } finally {
          if (uploads.get(workspaceId) === ctrl) {
            uploads.delete(workspaceId);
          }
        }
        if (landed) {
          uploaded++;
          // DALTON-HOOK(multi-file-upload): refresh this workspace's file list
          // as soon as each file lands while more remain in the queue; the
          // batch-end refresh in `finally` covers the final file.
          if (batch.queue.length > 0) onRefreshFiles?.();
        }
      }
    } finally {
      release();
      if (uploadBatches.get(workspaceId) === batch) uploadBatches.delete(workspaceId);
      put(workspaceId, { uploadProgress: null, uploadStatus: null, uploadSaving: false });
      if (uploaded > 0) onRefreshFiles?.();
      if (failures.length > 0) {
        if (!batch.isBatch) {
          setUploadError(failures[0].reason);
        } else {
          setUploadError(t('filePanel:uploadFailedSummary', {
            count: failures.length,
            details: failures.map((f) => `${f.name} (${f.reason})`).join('; '),
          }));
        }
      }
    }
  }, [workspaceId, put, uploads, uploadBatches, setUploadError, onRefreshFiles, blockedReason, describeAway, t]);

  /** Ends an upload still sending; once the workspace is taking the file it runs to the end. */
  const cancelUpload = useCallback(() => {
    const batch = uploadBatches.get(workspaceId);
    if (batch) {
      batch.aborted = true;
      batch.queue.length = 0;
    }
    uploads.get(workspaceId)?.abort();
  }, [uploads, uploadBatches, workspaceId]);

  const handleFileInputChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    // DALTON-HOOK(multi-file-upload): the picker is multi-select; take every file
    const files = Array.from(e.target.files ?? []);
    if (files.length > 0) void handleUpload(files);
    if (fileInputRef.current) fileInputRef.current.value = '';
  }, [handleUpload]);

  const handleDragEnter = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current++;
    if (e.dataTransfer.types.includes('Files')) {
      setIsDragOver(true);
    }
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current--;
    if (dragCounterRef.current === 0) {
      setIsDragOver(false);
    }
  }, []);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current = 0;
    setIsDragOver(false);
    // DALTON-HOOK(multi-file-upload): a drop can carry many files
    const files = Array.from(e.dataTransfer.files ?? []);
    if (files.length > 0) void handleUpload(files);
  }, [handleUpload]);

  return {
    uploadProgress,
    uploadStatus,
    uploadSaving,
    cancelUpload,
    uploadError,
    setUploadError,
    fileInputRef,
    isDragOver,
    handleUpload,
    handleFileInputChange,
    handleDragEnter,
    handleDragLeave,
    handleDragOver,
    handleDrop,
  };
}
