/* eslint-disable react-refresh/only-export-components */
import React, { useEffect, useId, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Share2, Users } from 'lucide-react';
import {
  apiErrorDetail,
  formatApiErrorDetail,
  isForbiddenError,
  isNotFoundError,
} from '@/api/errors';
import { Button } from '@/components/ui/button';
import { ModalShell } from '@/components/ui/ModalShell';
import { OverlayPortal } from '@/components/ui/overlay-portal';
import { ToggleSwitch } from '@/components/ui/switch';
// Direct module imports: the primitives barrel also re-exports the
// confirm dialog, which would pull its animation library onto first load.
import { DaltonInlineNotice } from '@/components/dalton/primitives/DaltonStatusBadge';
import { TOOLBAR_CHIP_CLASS, toolbarChipStyle } from '@/components/dalton/primitives/DaltonToolbarPill';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { queryKeys } from '@/lib/queryKeys';
import { cn } from '@/lib/utils';
import {
  fetchWorkspaceSettings,
  fetchWorkspaceSharing,
  updateWorkspaceSettings,
  updateWorkspaceSharing,
  type WorkspaceSettingsResponse,
  type WorkspaceSharingResponse,
} from '../../utils/api/workspaces';

export {
  fetchWorkspaceSettings,
  fetchWorkspaceSharing,
  updateWorkspaceSettings,
  updateWorkspaceSharing,
  type WorkspaceSettingsResponse,
  type WorkspaceSharingResponse,
};

export function useWorkspaceSharing(
  workspaceId: string | null | undefined,
  enabled = true,
) {
  const id = workspaceId ?? '';
  return useQuery<WorkspaceSharingResponse>({
    queryKey: queryKeys.dalton.sharing(id),
    queryFn: () => fetchWorkspaceSharing(id),
    enabled: Boolean(id) && enabled,
    staleTime: 30_000,
    retry: false,
  });
}

export function useUpdateWorkspaceSharing(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: { shared: boolean }) =>
      updateWorkspaceSharing(workspaceId, payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(queryKeys.dalton.sharing(workspaceId), updated);
      void queryClient.invalidateQueries({ queryKey: queryKeys.workspaces.team() });
    },
  });
}

export function useWorkspaceSettings(
  workspaceId: string | null | undefined,
  enabled = true,
) {
  const id = workspaceId ?? '';
  return useQuery<WorkspaceSettingsResponse>({
    queryKey: queryKeys.dalton.workspaceSettings(id),
    queryFn: () => fetchWorkspaceSettings(id),
    enabled: Boolean(id) && enabled,
    staleTime: 30_000,
    retry: false,
  });
}

export function useUpdateWorkspaceSettings(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: { team_memory_enabled: boolean }) =>
      updateWorkspaceSettings(workspaceId, payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(
        queryKeys.dalton.workspaceSettings(workspaceId),
        updated,
      );
    },
  });
}

export function WorkspaceSharingModal({
  workspaceId,
  readOnly = false,
  compact = false,
  open: controlledOpen,
  onOpenChange,
}: {
  workspaceId: string;
  readOnly?: boolean;
  compact?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}): React.ReactElement | null {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const titleId = useId();
  const shareTitleId = useId();
  const teamMemoryTitleId = useId();
  const isControlled = controlledOpen !== undefined;
  const [internalOpen, setInternalOpen] = useState(false);
  const open = isControlled ? controlledOpen : internalOpen;
  const setOpen = (next: boolean) => {
    if (!isControlled) {
      setInternalOpen(next);
    }
    onOpenChange?.(next);
  };
  const identity = useCallerIdentity({ revalidateOnOpen: true, open });
  const { hasCapability } = useCapabilities();
  const sharingCapable = hasCapability('colleague_sharing');
  const teamMemoryCapable = hasCapability('conversation_archive');
  const queriesEnabled = !isControlled || open;

  const sharingQuery = useWorkspaceSharing(workspaceId, sharingCapable && queriesEnabled);
  const settingsQuery = useWorkspaceSettings(
    workspaceId,
    teamMemoryCapable && identity.isInternal && !readOnly && queriesEnabled,
  );
  const mutation = useUpdateWorkspaceSharing(workspaceId);
  const settingsMutation = useUpdateWorkspaceSettings(workspaceId);

  const [draftShared, setDraftShared] = useState<boolean>(false);
  const [sharedEdited, setSharedEdited] = useState(false);
  const [draftTeamMemory, setDraftTeamMemory] = useState<boolean | null>(null);
  const [teamMemoryEdited, setTeamMemoryEdited] = useState(false);
  const [sharingWriteNotFound, setSharingWriteNotFound] = useState(false);
  const [settingsWriteNotFound, setSettingsWriteNotFound] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [lastOpenedKey, setLastOpenedKey] = useState<string | null>(open ? workspaceId : null);

  const openKey = open ? workspaceId : null;
  if (openKey !== lastOpenedKey) {
    setLastOpenedKey(openKey);
    if (openKey !== null) {
      setSaveError(null);
      setSharedEdited(false);
      setTeamMemoryEdited(false);
      setSharingWriteNotFound(false);
      setSettingsWriteNotFound(false);
    }
  }

  useEffect(() => {
    setSharingWriteNotFound(false);
    setSettingsWriteNotFound(false);
  }, [workspaceId]);

  const data = sharingCapable && !sharingWriteNotFound ? sharingQuery.data : undefined;
  const settingsData =
    teamMemoryCapable && identity.isInternal && !readOnly && !settingsWriteNotFound
      ? settingsQuery.data
      : undefined;
  const sharingReady =
    sharingCapable && data !== undefined && !sharingQuery.isError && !sharingWriteNotFound;
  const sharingNotFound =
    sharingCapable &&
    (sharingWriteNotFound || (sharingQuery.isError && isNotFoundError(sharingQuery.error)));
  const settingsLoaded =
    settingsData !== undefined && !settingsQuery.isError && !settingsWriteNotFound;
  const settingsNotFound =
    teamMemoryCapable &&
    identity.isInternal &&
    !readOnly &&
    (settingsWriteNotFound || (settingsQuery.isError && isNotFoundError(settingsQuery.error)));

  if (open && sharingReady) {
    const serverShared = data.shared === true;
    if (!sharedEdited && draftShared !== serverShared) {
      setDraftShared(serverShared);
    }
  }

  if (open && settingsLoaded) {
    const serverTeamMemory = settingsData.team_memory_enabled === true;
    if (!teamMemoryEdited && draftTeamMemory !== serverTeamMemory) {
      setDraftTeamMemory(serverTeamMemory);
    }
  }

  const hiddenByContext =
    !workspaceId ||
    (!sharingCapable && !teamMemoryCapable) ||
    data?.is_home === true ||
    settingsData?.is_home === true;

  const ownerExternal = (data?.owner_external ?? settingsData?.owner_external) === true;

  const canEditSharingByServer =
    sharingReady && !ownerExternal && data.is_home !== true && data.can_edit === true && !readOnly;

  const canEditTeamMemoryByServer =
    teamMemoryCapable &&
    identity.isInternal &&
    settingsLoaded &&
    (settingsData.can_edit_team_memory ?? settingsData.can_edit === true) &&
    !readOnly &&
    !ownerExternal;

  const showSharingSection = sharingReady && !ownerExternal && data.is_home !== true;
  const isOwnComputer = sharingReady && data.disabled_reason === 'own_computer';
  const showSharingError = sharingCapable && sharingQuery.isError && !sharingNotFound;
  const showSharingLoading = open && sharingCapable && sharingQuery.isPending;
  const showTeamMemorySection =
    teamMemoryCapable &&
    identity.isInternal &&
    !readOnly &&
    !ownerExternal &&
    settingsLoaded &&
    (settingsData.can_edit_team_memory ?? settingsData.can_edit === true);
  const showTeamMemoryError =
    teamMemoryCapable &&
    identity.isInternal &&
    !readOnly &&
    !ownerExternal &&
    settingsQuery.isError &&
    !settingsNotFound;
  const showTeamMemoryLoading =
    open &&
    teamMemoryCapable &&
    identity.isInternal &&
    !readOnly &&
    !ownerExternal &&
    settingsQuery.isPending;

  const hasModalContent =
    showSharingSection ||
    showSharingError ||
    showTeamMemorySection ||
    showTeamMemoryError;

  const hasVisibleModalBody =
    hasModalContent ||
    showSharingLoading ||
    showTeamMemoryLoading ||
    identity.isConfirming ||
    identity.status === 'error' ||
    saveError !== null;

  useEffect(() => {
    if (open && (hiddenByContext || !hasVisibleModalBody)) {
      if (!isControlled) {
        setInternalOpen(false);
      }
      onOpenChange?.(false);
    }
  }, [open, hiddenByContext, hasVisibleModalBody, isControlled, onOpenChange]);

  if (hiddenByContext || (!hasModalContent && (!open || !hasVisibleModalBody))) {
    return null;
  }

  if (isControlled && !open) {
    return null;
  }

  const currentShared: boolean | null = sharingReady ? data.shared === true : null;
  const identityReady = identity.status === 'ready' && !identity.isConfirming;
  const isPending = mutation.isPending || settingsMutation.isPending;

  const canEditSharing = canEditSharingByServer && identityReady;
  const canEditTeamMemory = canEditTeamMemoryByServer && identityReady;
  const canSaveAny = (canEditSharing || canEditTeamMemory) && !isPending;
  const isSharingDisabled = !canEditSharing || isPending;
  const isTeamMemoryDisabled = !canEditTeamMemory || isPending;

  const handleOpen = () => {
    setSaveError(null);
    setSharedEdited(false);
    setTeamMemoryEdited(false);
    setSharingWriteNotFound(false);
    setSettingsWriteNotFound(false);
    if (currentShared !== null) {
      setDraftShared(currentShared);
    }
    setDraftTeamMemory(
      settingsData !== undefined
        ? settingsData.team_memory_enabled === true
        : null,
    );
    setOpen(true);
  };

  const handleClose = () => {
    if (isPending) return;
    setSaveError(null);
    setOpen(false);
  };

  const handleSave = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || isPending) return;
    setSaveError(null);

    const latestCanEditSharing =
      sharingReady && !ownerExternal && data.is_home !== true && data.can_edit === true && !readOnly;
    const latestCanEditTeamMemory =
      teamMemoryCapable &&
      latest.isInternal &&
      settingsLoaded &&
      (settingsData.can_edit_team_memory ?? settingsData.can_edit === true) &&
      !readOnly &&
      !ownerExternal;

    const sharingChanged =
      sharedEdited && latestCanEditSharing && currentShared !== null && draftShared !== currentShared;

    const teamMemoryChanged =
      teamMemoryEdited &&
      latestCanEditTeamMemory &&
      draftTeamMemory !== null &&
      draftTeamMemory !== (settingsData.team_memory_enabled === true);

    if (!sharingChanged && !teamMemoryChanged) {
      if (!latestCanEditSharing && !latestCanEditTeamMemory) {
        return;
      }
      setOpen(false);
      return;
    }

    const tasks: Array<{ kind: 'sharing' | 'settings'; promise: Promise<unknown> }> = [];
    if (sharingChanged) {
      tasks.push({
        kind: 'sharing',
        promise: mutation.mutateAsync({ shared: draftShared }),
      });
    }
    if (teamMemoryChanged) {
      tasks.push({
        kind: 'settings',
        promise: settingsMutation.mutateAsync({
          team_memory_enabled: draftTeamMemory,
        }),
      });
    }

    const results = await Promise.allSettled(tasks.map((task) => task.promise));
    const rejections = results
      .map((res, idx) =>
        res.status === 'rejected' ? { kind: tasks[idx].kind, reason: res.reason } : null,
      )
      .filter((r): r is { kind: 'sharing' | 'settings'; reason: unknown } => r !== null);

    if (rejections.length > 0) {
      const notFoundRejections = rejections.filter((r) => isNotFoundError(r.reason));
      const otherRejections = rejections.filter((r) => !isNotFoundError(r.reason));

      let sharingHiddenBy404 = false;
      let settingsHiddenBy404 = false;
      if (notFoundRejections.length > 0) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.capabilities() });
        for (const rej of notFoundRejections) {
          if (rej.kind === 'sharing') {
            sharingHiddenBy404 = true;
            setSharedEdited(false);
            setSharingWriteNotFound(true);
            void queryClient.invalidateQueries({
              queryKey: queryKeys.dalton.sharing(workspaceId),
            });
          } else {
            settingsHiddenBy404 = true;
            setTeamMemoryEdited(false);
            setSettingsWriteNotFound(true);
            void queryClient.invalidateQueries({
              queryKey: queryKeys.dalton.workspaceSettings(workspaceId),
            });
          }
        }
      }

      if (otherRejections.length > 0) {
        if (otherRejections.some((r) => isForbiddenError(r.reason))) {
          void identity.revalidate();
        }
        const forbiddenWithDetail = otherRejections.find(
          (r) => isForbiddenError(r.reason) && apiErrorDetail(r.reason) != null,
        );
        setSaveError(
          forbiddenWithDetail
            ? formatApiErrorDetail(forbiddenWithDetail.reason)
            : t('dalton:teamMemory.saveFailed', '设置保存失败，请稍后重试'),
        );
        return;
      }

      const hasRemainingSection =
        (showSharingSection && !sharingHiddenBy404) ||
        (showTeamMemorySection && !settingsHiddenBy404);
      if (!hasRemainingSection) {
        setOpen(false);
      }
      return;
    }
    setOpen(false);
  };

  const modalPortal =
    open &&
    hasVisibleModalBody
      ? (
        <OverlayPortal everywhere>
          <ModalShell
            labelId={titleId}
            title={t('dalton:sharing.title')}
            onClose={handleClose}
            closeDisabled={isPending}
            width="narrow"
            density="form"
            footer={
              <div className="flex items-center justify-end gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleClose}
                  disabled={isPending}
                  data-testid="sharing-cancel-btn"
                >
                  {t('common.cancel')}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={!canSaveAny}
                  onClick={() => void handleSave()}
                  data-testid="sharing-save-btn"
                  style={{
                    backgroundColor: 'var(--color-btn-primary-bg)',
                    color: 'var(--color-btn-primary-text)',
                  }}
                >
                  {t('common.save')}
                </Button>
              </div>
            }
          >
            <div
              data-testid="workspace-sharing-modal"
              className="flex flex-col gap-4"
              style={{ color: 'var(--color-text-primary)' }}
            >
              {identity.isConfirming && (
                <DaltonInlineNotice tone="info" testId="workspace-sharing-identity-confirming">
                  {t('filePanel:share.confirmingIdentity')}
                </DaltonInlineNotice>
              )}
              {identity.status === 'error' && !identity.isConfirming && (
                <DaltonInlineNotice
                  tone="error"
                  testId="workspace-sharing-identity-error"
                  action={
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-9 md:h-7 text-xs"
                      onClick={() => void identity.revalidate()}
                      data-testid="workspace-sharing-identity-retry"
                    >
                      {t('common.retry')}
                    </Button>
                  }
                >
                  {t('filePanel:share.identityFailed')}
                </DaltonInlineNotice>
              )}

              {showSharingLoading && (
                <div
                  data-testid="workspace-sharing-loading"
                  className="flex items-center justify-between gap-3 text-xs"
                  style={{ color: 'var(--color-text-tertiary)' }}
                >
                  <span>{t('dalton:teamMemory.loading')}</span>
                </div>
              )}

              {showSharingError && (
                <DaltonInlineNotice
                  tone="error"
                  testId="workspace-sharing-load-error"
                  action={
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-9 md:h-7 text-xs"
                      onClick={() => void sharingQuery.refetch()}
                      disabled={sharingQuery.isFetching}
                      data-testid="workspace-sharing-load-retry"
                    >
                      {t('common.retry')}
                    </Button>
                  }
                >
                  {t('dalton:common.loadFailed')}
                </DaltonInlineNotice>
              )}

              {showSharingSection && (
                <div
                  data-testid="workspace-sharing-section"
                  className="flex items-center justify-between gap-3"
                >
                  <div className="flex flex-col gap-0.5 min-w-0">
                    <span
                      id={shareTitleId}
                      className="text-xs font-medium"
                      style={{ color: 'var(--color-text-secondary)' }}
                    >
                      {t('dalton:sharing.shareWithColleaguesTitle')}
                    </span>
                    <span
                      className="text-xs"
                      style={{ color: 'var(--color-text-tertiary)' }}
                      data-testid={isOwnComputer ? 'workspace-sharing-disabled-reason' : undefined}
                    >
                      {isOwnComputer
                        ? t('dalton:sharing.disabledOwnComputer')
                        : t('dalton:sharing.shareWithColleaguesDesc')}
                    </span>
                  </div>
                  <ToggleSwitch
                    checked={draftShared}
                    disabled={isSharingDisabled}
                    ariaBusy={mutation.isPending}
                    ariaLabel={t('dalton:sharing.shareWithColleaguesTitle')}
                    ariaDescribedBy={shareTitleId}
                    testId="workspace-sharing-switch"
                    onChange={() => {
                      if (isSharingDisabled) return;
                      setSharedEdited(true);
                      setDraftShared((prev) => !prev);
                    }}
                  />
                </div>
              )}

              {showTeamMemoryLoading && (
                <div
                  data-testid="workspace-team-memory-loading"
                  className={cn(
                    'flex items-center justify-between gap-3 text-xs',
                    (showSharingSection || showSharingError) && 'rule-t pt-3',
                  )}
                  style={{ color: 'var(--color-text-tertiary)' }}
                >
                  <span>{t('dalton:teamMemory.loading')}</span>
                </div>
              )}

              {showTeamMemoryError && (
                <div className={cn((showSharingSection || showSharingError) && 'rule-t pt-3')}>
                  <DaltonInlineNotice
                    tone="error"
                    testId="workspace-team-memory-error"
                    action={
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-9 md:h-7 text-xs"
                        onClick={() => void settingsQuery.refetch()}
                        disabled={settingsQuery.isFetching}
                        data-testid="workspace-team-memory-retry"
                      >
                        {t('common.retry')}
                      </Button>
                    }
                  >
                    {t('dalton:common.loadFailed')}
                  </DaltonInlineNotice>
                </div>
              )}

              {showTeamMemorySection && (
                <div
                  data-testid="workspace-team-memory-section"
                  className={cn(
                    'flex items-center justify-between gap-3',
                    (showSharingSection || showSharingError) && 'rule-t pt-3',
                  )}
                >
                  <div className="flex flex-col gap-0.5 min-w-0">
                    <span
                      id={teamMemoryTitleId}
                      className="text-xs font-medium"
                      style={{ color: 'var(--color-text-secondary)' }}
                    >
                      {t('dalton:teamMemory.workspaceTitle')}
                    </span>
                    <span
                      className="text-xs"
                      style={{ color: 'var(--color-text-tertiary)' }}
                    >
                      {t('dalton:teamMemory.workspaceDesc')}
                    </span>
                  </div>
                  <ToggleSwitch
                    checked={draftTeamMemory === true}
                    disabled={isTeamMemoryDisabled}
                    ariaBusy={settingsMutation.isPending}
                    ariaLabel={t('dalton:teamMemory.workspaceTitle')}
                    ariaDescribedBy={teamMemoryTitleId}
                    testId="workspace-team-memory-switch"
                    onChange={() => {
                      if (isTeamMemoryDisabled) return;
                      setTeamMemoryEdited(true);
                      setDraftTeamMemory(
                        (prev) =>
                          !(
                            prev !== null
                              ? prev
                              : settingsData.team_memory_enabled === true
                          ),
                      );
                    }}
                  />
                </div>
              )}

              {saveError && (
                <DaltonInlineNotice
                  tone="error"
                  testId="workspace-sharing-save-error"
                >
                  <div className="flex items-center gap-2">
                    <AlertTriangle className="h-4 w-4 shrink-0" />
                    <span>{saveError}</span>
                  </div>
                </DaltonInlineNotice>
              )}

            </div>
          </ModalShell>
        </OverlayPortal>
        )
      : null;

  if (isControlled) {
    return modalPortal;
  }

  return (
    <div
      className="inline-flex items-center relative"
      data-testid="workspace-sharing-control"
      data-compact={compact ? 'true' : undefined}
    >
      <button
        type="button"
        onClick={handleOpen}
        data-testid="workspace-sharing-button"
        data-compact={compact ? 'true' : undefined}
        className={cn(
          TOOLBAR_CHIP_CLASS,
          'press cursor-pointer hover:bg-(--color-bg-subtle) tap-target',
          compact && 'w-8 justify-center px-0',
        )}
        style={toolbarChipStyle('neutral')}
        title={t('dalton:sharing.title')}
        aria-label={compact ? t('dalton:sharing.title') : undefined}
      >
        {compact ? (
          <Users className="h-3.5 w-3.5 shrink-0 opacity-75" aria-hidden="true" />
        ) : (
          <>
            <Share2 className="h-3.5 w-3.5 shrink-0 opacity-75" />
            <span>{t('dalton:sharing.title')}</span>
          </>
        )}
      </button>

      {modalPortal}
    </div>
  );
}
