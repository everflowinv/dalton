import React, { useEffect, useRef, useState, type RefObject } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { apiErrorDetail, formatApiErrorDetail, isForbiddenError } from '@/api/errors';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from '@/components/ui/dialog';
import { Loader } from '@/components/ui/loader';
import { toast } from '@/components/ui/use-toast';
import { useAuth } from '@/contexts/AuthContext';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { refreshArtifactRecord } from '@/lib/artifactCache';
import { queryKeys } from '@/lib/queryKeys';
import ConfirmDialog from '@/components/ui/confirm-dialog';
import {
  getMonitorDetail,
  getSharedDocumentByArtifact,
  isMonitorRedirect,
  listCompanyMembers,
  updateMonitor,
  updateSharedDocument,
  type CompanyMemberOption,
  type MonitorDetail,
  type MonitorSummary,
  type MonitorVisibility,
  type SharedDocumentSummary,
} from './api';
import { MonitorVisibilityFields } from './MonitorVisibilityFields';
import {
  canEditMonitorVisibility,
  canEditSharedDocumentVisibility,
  resolveEffectiveMonitorVisibility,
  useMonitorPublicAllowed,
} from './monitorVisibility';

function sameMemberSet(a: readonly string[], b: readonly string[]): boolean {
  const setA = new Set(a);
  const setB = new Set(b);
  if (setA.size !== setB.size) return false;
  for (const id of setA) {
    if (!setB.has(id)) return false;
  }
  return true;
}

export type VisibilityTarget =
  | { kind: 'monitor'; item: MonitorSummary }
  | { kind: 'sharedDocument'; item: SharedDocumentSummary };

interface LoadedVisibilityTarget {
  title: string;
  visibility: MonitorVisibility;
  member_user_ids: string[];
  workspace_id: string | null | undefined;
  monitor?: MonitorSummary;
  sharedDocument?: SharedDocumentSummary;
}

export interface MonitorVisibilityDialogProps {
  open: boolean;
  target: VisibilityTarget | null;
  onClose: () => void;
}

export function MonitorVisibilityDialog({
  open,
  target,
  onClose,
}: MonitorVisibilityDialogProps): React.ReactElement {
  const busyRef = useRef(false);
  const isOpen = open && target !== null;

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !busyRef.current) {
          onClose();
        }
      }}
    >
      <DialogContent
        className="sm:max-w-md"
      >
        {isOpen && target && (
          <MonitorVisibilityForm
            key={target.kind === 'monitor' ? `monitor:${target.item.monitor_id}` : `doc:${target.item.artifact_id}`}
            open={isOpen}
            target={target}
            busyRef={busyRef}
            onClose={onClose}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function MonitorVisibilityForm({
  open,
  target,
  busyRef,
  onClose,
}: {
  open: boolean;
  target: VisibilityTarget;
  busyRef: RefObject<boolean>;
  onClose: () => void;
}): React.ReactElement {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const { userId } = useAuth();
  const identity = useCallerIdentity({ revalidateOnOpen: true, open });

  const [loadAttempt, setLoadAttempt] = useState(0);
  const [detailState, setDetailState] = useState<{
    attempt: number;
    status: 'loading' | 'ready' | 'error';
    loaded: LoadedVisibilityTarget | null;
  }>({ attempt: 0, status: 'loading', loaded: null });

  const targetKey =
    target.kind === 'monitor' ? target.item.slug : target.item.artifact_id;

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    if (target.kind === 'monitor') {
      void getMonitorDetail(target.item.slug)
        .then((detail) => {
          if (cancelled) return;
          if (isMonitorRedirect(detail)) {
            setDetailState({ attempt: loadAttempt, status: 'error', loaded: null });
            return;
          }
          qc.setQueryData<MonitorDetail>(queryKeys.daltonMonitors.detail(target.item.slug), detail);
          setDetailState({
            attempt: loadAttempt,
            status: 'ready',
            loaded: {
              title: detail.monitor.title,
              visibility: detail.monitor.visibility,
              member_user_ids: detail.monitor.member_user_ids ?? [],
              workspace_id: detail.monitor.workspace_id,
              monitor: detail.monitor,
            },
          });
        })
        .catch(() => {
          if (cancelled) return;
          setDetailState({ attempt: loadAttempt, status: 'error', loaded: null });
        });
    } else {
      void getSharedDocumentByArtifact(target.item.artifact_id)
        .then((doc) => {
          if (cancelled) return;
          if (!doc) {
            setDetailState({ attempt: loadAttempt, status: 'error', loaded: null });
            return;
          }
          qc.setQueryData(queryKeys.daltonMonitors.sharedDocumentByArtifact(target.item.artifact_id), doc);
          setDetailState({
            attempt: loadAttempt,
            status: 'ready',
            loaded: {
              title: doc.file_name || doc.title,
              visibility: doc.visibility,
              member_user_ids: doc.member_user_ids ?? [],
              workspace_id: doc.workspace_id,
              sharedDocument: doc,
            },
          });
        })
        .catch(() => {
          if (cancelled) return;
          setDetailState({ attempt: loadAttempt, status: 'error', loaded: null });
        });
    }
    return () => {
      cancelled = true;
    };
  }, [open, target.kind, targetKey, loadAttempt, qc]);

  const detailLoading = detailState.attempt !== loadAttempt || detailState.status === 'loading';
  const detailError = detailState.attempt === loadAttempt && detailState.status === 'error';
  const freshTarget =
    detailState.attempt === loadAttempt && detailState.status === 'ready'
      ? detailState.loaded
      : null;

  const isExternal = identity.isExternal;
  const isAdmin = identity.canPublishPublic;
  const isIdentityBlocked = identity.status !== 'ready' || identity.isConfirming;
  const publicLinksAllowed = useMonitorPublicAllowed(
    freshTarget?.workspace_id ?? target.item.workspace_id,
  );
  const canEditFresh =
    freshTarget !== null &&
    (freshTarget.monitor
      ? canEditMonitorVisibility(freshTarget.monitor, userId)
      : freshTarget.sharedDocument
        ? canEditSharedDocumentVisibility(freshTarget.sharedDocument, userId)
        : false);

  const [visibilityDraft, setVisibilityDraft] = useState<MonitorVisibility | null>(null);
  const [membersDraft, setMembersDraft] = useState<string[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [publicConfirmOpen, setPublicConfirmOpen] = useState(false);
  const [publicReselectRequired, setPublicReselectRequired] = useState(false);

  const prevReadyTierRef = useRef<string | null>(identity.status === 'ready' ? identity.tier : null);
  useEffect(() => {
    if (identity.status !== 'ready') {
      setPublicConfirmOpen(false);
      return;
    }
    const prevTier = prevReadyTierRef.current;
    prevReadyTierRef.current = identity.tier;
    if (prevTier === 'admin' && identity.tier === 'internal') {
      setPublicConfirmOpen(false);
      if (visibilityDraft === 'public' || freshTarget?.visibility === 'public') {
        setVisibilityDraft(null);
        setPublicReselectRequired(true);
      }
    } else if (identity.tier === 'external') {
      setPublicConfirmOpen(false);
      setPublicReselectRequired(false);
      setMembersDraft(null);
      if (visibilityDraft !== null && visibilityDraft !== 'own') {
        setVisibilityDraft(null);
      }
    } else if (identity.tier === 'admin') {
      setPublicReselectRequired(false);
    }
  }, [identity.status, identity.tier, visibilityDraft, freshTarget?.visibility]);

  useEffect(() => {
    busyRef.current = saving;
  }, [saving, busyRef]);

  const rawVisibility: MonitorVisibility | null =
    freshTarget === null
      ? null
      : publicReselectRequired && visibilityDraft === null
        ? null
        : (visibilityDraft ?? freshTarget.visibility);
  const effectiveVisibility =
    freshTarget === null
      ? null
      : resolveEffectiveMonitorVisibility({
          visibility: rawVisibility,
          isExternal,
          isAdmin,
          publicAllowed: publicLinksAllowed,
        });
  const effectiveMembers = membersDraft ?? freshTarget?.member_user_ids ?? [];

  const companyMembersQuery = useQuery<CompanyMemberOption[]>({
    queryKey: queryKeys.daltonMonitors.companyMembers(),
    queryFn: listCompanyMembers,
    enabled:
      open &&
      freshTarget !== null &&
      canEditFresh &&
      identity.status === 'ready' &&
      !isExternal &&
      effectiveVisibility === 'members',
    staleTime: 60_000,
  });

  const membersInvalid = effectiveVisibility === 'members' && effectiveMembers.length === 0;
  const hasChanges =
    freshTarget !== null &&
    effectiveVisibility !== null &&
    (effectiveVisibility !== freshTarget.visibility ||
      (effectiveVisibility === 'members' &&
        !sameMemberSet(effectiveMembers, freshTarget.member_user_ids)));

  const canSave =
    !saving &&
    !isIdentityBlocked &&
    !detailLoading &&
    !detailError &&
    canEditFresh &&
    effectiveVisibility !== null &&
    !membersInvalid &&
    hasChanges;

  const handleVisibilityChange = (next: MonitorVisibility) => {
    setVisibilityDraft(next);
    setPublicReselectRequired(false);
  };

  const handleToggleMember = (memberId: string) => {
    const latest = identity.getLatestIdentity();
    if (
      saving ||
      !canEditFresh ||
      latest.isConfirming ||
      latest.status !== 'ready' ||
      latest.isExternal
    ) {
      return;
    }
    const next = effectiveMembers.includes(memberId)
      ? effectiveMembers.filter((id) => id !== memberId)
      : [...effectiveMembers, memberId];
    setMembersDraft(next);
  };

  const executeSave = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (!freshTarget || !canSave || effectiveVisibility === null) return;
    if (latest.isExternal && effectiveVisibility !== 'own') return;
    if (effectiveVisibility === 'public' && (!latest.canPublishPublic || !publicLinksAllowed)) return;

    const payload = {
      visibility: effectiveVisibility,
      member_user_ids: effectiveVisibility === 'members' ? effectiveMembers : [],
    };
    setSaving(true);
    try {
      let artifactId: string | null | undefined;
      let workspaceId: string | null | undefined;
      if (freshTarget.monitor) {
        const updated = await updateMonitor(freshTarget.monitor.slug, payload);
        qc.setQueryData<MonitorDetail>(queryKeys.daltonMonitors.detail(freshTarget.monitor.slug), updated);
        qc.setQueryData<MonitorSummary[]>(queryKeys.daltonMonitors.list(), (prev) =>
          prev?.map((item) => (item.monitor_id === updated.monitor.monitor_id ? updated.monitor : item)),
        );
        artifactId = updated.monitor.artifact_id ?? freshTarget.monitor.artifact_id;
        workspaceId = updated.monitor.workspace_id ?? freshTarget.monitor.workspace_id;
        if (artifactId) {
          qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifactId), updated.monitor);
        }
      } else if (freshTarget.sharedDocument) {
        const doc = freshTarget.sharedDocument;
        const updated = await updateSharedDocument(doc.artifact_id, payload);
        qc.setQueryData(queryKeys.daltonMonitors.sharedDocumentByArtifact(doc.artifact_id), updated.document);
        artifactId = doc.artifact_id;
        workspaceId = updated.document.workspace_id ?? doc.workspace_id;
      }
      if (artifactId) {
        refreshArtifactRecord(qc, { artifactId, workspaceId: workspaceId ?? undefined });
      } else if (workspaceId) {
        void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
        void qc.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(workspaceId) });
      }
      void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      toast({ description: t('monitors:visibilityDialog.savedToast') });
      onClose();
    } catch (err) {
      if (isForbiddenError(err)) {
        void identity.revalidate();
      }
      const description =
        isForbiddenError(err) && apiErrorDetail(err) != null
          ? formatApiErrorDetail(err)
          : t('monitors:visibilityDialog.saveFailed');
      toast({ description, variant: 'destructive' });
    } finally {
      setSaving(false);
    }
  };

  const handleSave = () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (!freshTarget || !canSave || effectiveVisibility === null) return;
    if (effectiveVisibility === 'public' && freshTarget.visibility !== 'public') {
      if (!latest.canPublishPublic || !publicLinksAllowed) return;
      setPublicConfirmOpen(true);
      return;
    }
    void executeSave();
  };

  const displayTitle =
    freshTarget?.title ??
    (target.kind === 'monitor' ? target.item.title : target.item.file_name);

  return (
    <>
      <DialogTitle
        className="flex min-w-0 pr-6 text-base font-semibold"
        style={{ color: 'var(--color-text-primary)' }}
      >
        <span className="truncate">{t('monitors:visibilityDialog.title')}</span>
      </DialogTitle>
      <DialogDescription className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
        {t('monitors:visibilityDialog.description', { title: displayTitle })}
      </DialogDescription>

      <div className="flex flex-col gap-4 pt-1">
        {identity.isConfirming && (
          <div
            role="status"
            className="flex items-center gap-2 rounded-md border px-3 py-2 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-text-secondary)' }}
          >
            <Loader size={12} className="text-(--color-text-tertiary)" />
            <span>{t('monitors:dialog.confirmingIdentity')}</span>
          </div>
        )}
        {!identity.isConfirming && identity.status === 'error' && (
          <div
            role="alert"
            className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-warning)' }}
          >
            <span>{t('monitors:dialog.identityFailed')}</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-9 md:h-6 px-2 text-xs"
              onClick={() => void identity.revalidate()}
            >
              {t('common.retry')}
            </Button>
          </div>
        )}

        <div
          className="flex flex-col gap-3 rounded-lg border p-3"
          style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-bg-card)' }}
        >
          {detailLoading ? (
            <div className="flex items-center gap-2 py-2 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              <Loader size={14} />
              <span>{t('common.loading')}</span>
            </div>
          ) : detailError || !freshTarget ? (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 text-xs"
              style={{ color: 'var(--color-warning)' }}
            >
              <span>{t('monitors:loadFailed')}</span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-9 md:h-6 px-2 text-xs"
                onClick={() => setLoadAttempt((n) => n + 1)}
              >
                {t('common.retry')}
              </Button>
            </div>
          ) : (
            <MonitorVisibilityFields
              value={effectiveVisibility}
              onChange={handleVisibilityChange}
              selectedMembers={effectiveMembers}
              onToggleMember={handleToggleMember}
              companyMembers={companyMembersQuery.data ?? []}
              companyMembersLoading={companyMembersQuery.isLoading}
              companyMembersError={companyMembersQuery.isError}
              onRetryCompanyMembers={() => void companyMembersQuery.refetch()}
              isExternal={isExternal}
              isAdmin={isAdmin}
              publicAllowed={publicLinksAllowed}
              disabled={saving || isIdentityBlocked || !canEditFresh}
              membersInvalid={membersInvalid}
              visibilityNotices={
                <>
                  {publicReselectRequired && effectiveVisibility === null && (
                    <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                      {t('monitors:dialog.adminDowngradedReselectHint')}
                    </p>
                  )}
                  {identity.isInternal &&
                    (!isAdmin || !publicLinksAllowed) &&
                    !publicReselectRequired &&
                    freshTarget.visibility === 'public' &&
                    effectiveVisibility === null && (
                      <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                        {t('monitors:dialog.nonAdminPublicDowngradeHint')}
                      </p>
                    )}
                </>
              }
            />
          )}
        </div>

        <div className="flex items-center justify-end gap-2 pt-1">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => {
              if (!saving) onClose();
            }}
            disabled={saving}
          >
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            size="sm"
            className="gap-1.5"
            onClick={handleSave}
            disabled={!canSave}
          >
            {saving && <Loader size={14} style={{ color: 'inherit' }} />}
            {t('monitors:visibilityDialog.save')}
          </Button>
        </div>
      </div>

      <ConfirmDialog
        open={publicConfirmOpen}
        onOpenChange={setPublicConfirmOpen}
        title={t('monitors:dialog.publicConfirmTitle')}
        message={t('monitors:dialog.publicConfirmMessage')}
        confirmLabel={t('monitors:dialog.publicConfirmButton')}
        confirmDisabled={isIdentityBlocked || saving}
        onConfirm={executeSave}
      />
    </>
  );
}
