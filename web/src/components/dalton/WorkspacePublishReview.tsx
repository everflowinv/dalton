// Dalton workspace file publish review: 4-tier monitor/shared-document ACLs,
// live caller identity verification, colleague auto-publish pause CAS tokens,
// and upstream LinkShown optimistic concurrency check.
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { Check, Copy, ExternalLink, Link2, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import { Button } from '@/components/ui/button';
import { DialogDescription, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Loader } from '@/components/ui/loader';
import { Select } from '@/components/ui/select';
import { ToggleSwitch } from '@/components/ui/switch';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { toast } from '@/components/ui/use-toast';
import { cn } from '@/lib/utils';
import { apiErrorDetail, formatApiErrorDetail, isForbiddenError } from '@/api/errors';
import { refreshArtifactRecord } from '@/lib/artifactCache';
import { formatBytes } from '@/lib/format';
import { pageLoadsOf } from '@/lib/pageLoads';
import { queryKeys } from '@/lib/queryKeys';
import { useCopyShareLink } from '@/hooks/useCopyShareLink';
import { useIsMobile } from '@/hooks/useIsMobile';
import { isCoarsePointer } from '@/lib/dalton/pointer';
import { canStopDaltonShare } from '@/lib/dalton/headerUnshare';
import { useLocale } from '@/hooks/useLocale';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useCallerIdentity, type CallerIdentity } from '@/hooks/useCallerIdentity';
import { useWorkspace } from '@/hooks/useWorkspace';
import {
  linkShown,
  useArtifactPublishing,
  useFileLeftOut,
  useFileLeftOutPending,
  sharedSeq,
  type OwnedArtifact,
} from '@/hooks/useArtifact';
import ConfirmDialog from '@/components/ui/confirm-dialog';
import { CheckboxChoice } from '@/components/ui/choice';
import { MonitorVisibilityFields } from '@/pages/Monitors/MonitorVisibilityFields';
import {
  resolveEffectiveMonitorVisibility,
  useMonitorPublicAllowed,
} from '@/pages/Monitors/monitorVisibility';
import {
  getMonitorByArtifact,
  getSharedDocumentByArtifact,
  listCompanyMembers,
  MONITOR_CATEGORIES,
  monitorShareUrl,
  publishMonitor,
  shareDocument,
  switchShareMode,
  updateMonitor,
  updateSharedDocument,
  type CompanyMemberOption,
  type MonitorCategory,
  type MonitorSummary,
  type MonitorVisibility,
  type SharedDocumentSummary,
} from '@/pages/Monitors/api';
import { copyMonitorShareLink } from '@/lib/dalton/monitorShareLink';
import { resolvePublishStatus } from '@/lib/dalton/publishStatus';
import {
  deletePendingPauseToken,
  detailWorkspaceIdFromKey,
  getPendingPauseToken,
  setPendingPauseToken,
  subscribePendingPauseTokens,
} from '@/lib/dalton/pendingPauseTokens';
import { isHtmlFile } from '@/pages/ChatAgent/utils/filePaths';
import type {
  Artifact,
  ArtifactStatus,
  ShareFileEntry,
  Workspace,
  WorkspacesResponse,
} from '@/types/api';
import { ReviewList, VersionList, type Outcome } from '@/pages/ChatAgent/components/PublishReview';
import { PublishWarning } from '@/pages/ChatAgent/components/PublishWarning';
import type { PageScouting } from '@/pages/ChatAgent/components/viewers/html/usePageScout';
import { basename, dirname } from '@/pages/ChatAgent/utils/fileRefResolver';
import { shareLinkHref } from '@/pages/ChatAgent/utils/api/shareLinks';
import { filesChangedIn, isSharingChanged, publishIssue, refusalIn } from '@/pages/ChatAgent/components/filePanel/usePublish';
import { useAccount } from '@/hooks/useAccount';
import { useLinkStanding } from '@/hooks/useLinkStanding';
import { RULE } from '@/lib/accountRules';
import { LinkRuleNote } from '@/components/organization/LinkRuleNote';

/** The server takes a label of 1 to 200 characters. */
const LABEL_MAX = 200;

function WorkspaceFileRow({ artifactId, entry, added, leftOut, gutter, locked, identity, onLeftOutError }: {
  artifactId: string;
  entry: ShareFileEntry;
  added: boolean;
  leftOut: boolean;
  gutter: boolean;
  locked: boolean;
  identity: CallerIdentity;
  onLeftOutError: (err: unknown) => void;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const isMobile = useIsMobile();
  const toggle = useFileLeftOut(artifactId);
  const out = toggle.isPending ? toggle.variables.leftOut : leftOut;
  const dir = dirname(entry.path);
  const name = basename(entry.path);
  const detailText = out
    ? t('publish:leftOutDetail')
    : t(`shareLink.reasonDetail.${entry.reason === 'loaded' && entry.optional ? 'loadedBefore' : entry.reason}`);
  const showInlineDetail = (isMobile || isCoarsePointer()) && (out || (added && !out) || entry.reason !== 'entry');
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <li
          tabIndex={0}
          className="flex flex-col gap-0.5 px-3 py-1.5 text-xs outline-none hover:bg-(--color-bg-hover) focus-visible:bg-(--color-bg-hover)"
          data-selectable
        >
          <div className="flex items-center gap-3 min-w-0">
            {leftOut || entry.optional ? (
              <input
                type="checkbox"
                className="h-3.5 w-3.5 shrink-0 cursor-pointer accent-(--color-graphite) disabled:cursor-not-allowed"
                aria-label={t('publish:includeFile', { file: name })}
                checked={!out}
                disabled={locked || toggle.isPending}
                onChange={(e) => {
                  const latest = identity.getLatestIdentity();
                  if (
                    locked ||
                    latest.isConfirming ||
                    latest.status !== 'ready' ||
                    latest.isExternal ||
                    !latest.canActAsOwner
                  ) {
                    return;
                  }
                  toggle.mutate(
                    { path: entry.path, leftOut: !e.target.checked },
                    { onError: onLeftOutError },
                  );
                }}
              />
            ) : gutter && <span aria-hidden className="w-3.5 shrink-0" />}
            <span className="flex flex-1 min-w-0 pointer-coarse:block pointer-coarse:wrap-anywhere">
              {dir && (
                <span className="min-w-0 truncate pointer-coarse:whitespace-normal" style={{ color: 'var(--color-text-tertiary)' }}>
                  {dir}/
                </span>
              )}
              <span
                className="shrink-0 max-w-full truncate pointer-coarse:whitespace-normal"
                style={{ color: out ? 'var(--color-text-tertiary)' : 'var(--color-text-primary)' }}
              >
                {name}
              </span>
            </span>
            <span className="shrink-0 tabular-nums" style={{ color: 'var(--color-text-tertiary)' }}>
              {entry.size !== null && formatBytes(entry.size, locale)}
            </span>
            <span
              className="shrink-0 w-auto md:w-24 text-right"
              style={{ color: added && !out ? 'var(--color-warning)' : 'var(--color-text-quaternary)' }}
            >
              {out ? t('publish:leftOut') : added ? t('publish:notShared') : t(`shareLink.reason.${entry.reason}`)}
            </span>
          </div>
          {showInlineDetail && (
            <p
              data-testid="publish-file-inline-reason"
              className={cn('text-[11px] leading-snug wrap-anywhere', gutter && 'pl-[26px]')}
              style={{ color: added && !out ? 'var(--color-warning)' : 'var(--color-text-tertiary)' }}
            >
              {detailText}
              {added && !out ? ` · ${t('publish:notSharedDetail')}` : ''}
            </p>
          )}
        </li>
      </TooltipTrigger>
      <TooltipContent side="top" align="start" className="max-w-md">
        <p className="wrap-anywhere">{entry.path}</p>
        <p className="mt-1" style={{ color: 'var(--color-text-tertiary)' }}>
          {detailText}
        </p>
        {added && !out && <p className="mt-1" style={{ color: 'var(--color-warning)' }}>{t('publish:notSharedDetail')}</p>}
      </TooltipContent>
    </Tooltip>
  );
}

export function WorkspacePublishReview({
  open,
  owned,
  statusQuery,
  scout,
  workspaceId,
  name,
  unshareOnly = false,
  onBusy,
  onClose,
}: {
  open: boolean;
  owned: OwnedArtifact;
  statusQuery: UseQueryResult<ArtifactStatus, Error>;
  scout: Pick<PageScouting, 'holding' | 'failed' | 'retry' | 'element'>;
  workspaceId: string;
  name: string;
  unshareOnly?: boolean;
  onBusy: (busy: boolean) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const qc = useQueryClient();
  const identity = useCallerIdentity({ revalidateOnOpen: true, open });
  const { hasCapability } = useCapabilities();
  const colleagueSharingCapable = hasCapability('colleague_sharing');
  const colleagueSharingEnabled = identity.colleagueSharingEnabled;
  const colleagueSharingKnown = identity.status === 'ready';
  const isExternal = identity.isExternal;
  const isAdmin = identity.canPublishPublic;
  const isIdentityBlocked = identity.status !== 'ready' || identity.isConfirming;

  const artifact = owned.record ?? null;
  const latestSeq = artifact?.latest_seq ?? 0;
  const visitorsAt = sharedSeq(artifact);
  const { unshare, keepUpdated } = useArtifactPublishing();
  const changingList = useFileLeftOutPending(artifact?.artifact_id ?? '');
  const { setterName, orgT } = useAccount();
  const { copy, copiedCode } = useCopyShareLink();

  const isHtmlPage = isHtmlFile(artifact?.path ?? name);
  const existingMonitorQuery = useQuery<MonitorSummary | null>({
    queryKey: queryKeys.daltonMonitors.byArtifact(artifact?.artifact_id ?? ''),
    queryFn: () => getMonitorByArtifact(artifact!.artifact_id),
    enabled: Boolean(artifact?.artifact_id) && isHtmlPage,
    staleTime: 10_000,
    retry: false,
  });
  const existingSharedDocQuery = useQuery<SharedDocumentSummary | null>({
    queryKey: queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact?.artifact_id ?? ''),
    queryFn: () => getSharedDocumentByArtifact(artifact!.artifact_id),
    enabled: Boolean(artifact?.artifact_id),
    staleTime: 10_000,
    retry: false,
  });
  const existingSharedDoc = existingSharedDocQuery.data ?? null;
  const existingMonitor = isHtmlPage ? (existingMonitorQuery.data ?? null) : null;
  // Effective share follows document row ?? monitor row.
  const activeShare = existingSharedDoc ?? existingMonitor;
  const currentIsMonitor = Boolean(isHtmlPage && !existingSharedDoc && existingMonitor);
  const existingMonitorPending =
    Boolean(artifact?.artifact_id)
    && (existingSharedDocQuery.isPending || (isHtmlPage && existingMonitorQuery.isPending));
  const existingMonitorFailed =
    Boolean(artifact?.artifact_id)
    && (existingSharedDocQuery.isError || (isHtmlPage && existingMonitorQuery.isError));
  const existingShareFetching =
    existingSharedDocQuery.isFetching || (isHtmlPage && existingMonitorQuery.isFetching);

  const [asDashboardDraft, setAsDashboardDraft] = useState<boolean | null>(null);
  const [label, setLabel] = useState('');
  const [titleDraft, setTitleDraft] = useState<string | null>(null);
  const [categoryDraft, setCategoryDraft] = useState<MonitorCategory | null>(null);
  const [visibilityDraft, setVisibilityDraft] = useState<MonitorVisibility | null>(null);
  const [membersDraft, setMembersDraft] = useState<string[] | null>(null);
  const [keepDraft, setKeepDraft] = useState<boolean | null>(null);
  const [publicConfirmOpen, setPublicConfirmOpen] = useState(false);
  const [publicReselectRequired, setPublicReselectRequired] = useState(false);
  const [downgradingToOwn, setDowngradingToOwn] = useState(false);
  const [publishingMonitor, setPublishingMonitor] = useState(false);
  const [switchingMode, setSwitchingMode] = useState(false);
  const [updatingKeep, setUpdatingKeep] = useState(false);
  const [awaitingStopRefresh, setAwaitingStopRefresh] = useState(false);
  const [copiedPermalink, setCopiedPermalink] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  const monitorStateReady =
    !artifact?.artifact_id
    || (!existingMonitorPending && !existingMonitorFailed && !awaitingStopRefresh);
  const effectiveAsDashboard = isHtmlPage ? (asDashboardDraft ?? currentIsMonitor) : false;

  const clearDrafts = () => {
    setAsDashboardDraft(null);
    setTitleDraft(null);
    setCategoryDraft(null);
    setVisibilityDraft(null);
    setMembersDraft(null);
    setKeepDraft(null);
    setLabel('');
  };

  const prevReadyTierRef = useRef<string | null>(identity.status === 'ready' ? identity.tier : null);
  useEffect(() => {
    if (identity.status !== 'ready') {
      setPublicConfirmOpen(false);
      return;
    }
    const prevTier = prevReadyTierRef.current;
    prevReadyTierRef.current = identity.tier;
    if (prevTier !== null && prevTier !== identity.tier) {
      setAsDashboardDraft(null);
    }
    if (prevTier === 'admin' && identity.tier === 'internal') {
      setPublicConfirmOpen(false);
      if (visibilityDraft === 'public' || activeShare?.visibility === 'public') {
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
  }, [identity.status, identity.tier, visibilityDraft, activeShare?.visibility]);

  const trackWorkspacePause =
    !unshareOnly && colleagueSharingCapable && colleagueSharingKnown && colleagueSharingEnabled;
  const trackPublishResponsePause =
    !unshareOnly && colleagueSharingCapable && (!colleagueSharingKnown || colleagueSharingEnabled);
  const workspaceQuery = useWorkspace(trackWorkspacePause ? workspaceId : null);
  const refetchWorkspace = workspaceQuery.refetch;
  useEffect(() => {
    if (trackWorkspacePause && workspaceId && refetchWorkspace) {
      void refetchWorkspace();
    }
  }, [trackWorkspacePause, workspaceId, refetchWorkspace]);
  const trackPublishResponsePauseRef = useRef(trackPublishResponsePause);
  useEffect(() => {
    trackPublishResponsePauseRef.current = trackPublishResponsePause;
  }, [trackPublishResponsePause]);
  const [pauseNotice, setPauseNotice] = useState<string | null>(null);
  const subscribeCachedDetail = useCallback(
    (onStoreChange: () => void) => {
      if (!trackPublishResponsePause || trackWorkspacePause) return () => {};
      return qc.getQueryCache().subscribe((event) => {
        if (detailWorkspaceIdFromKey(event.query.queryKey) === workspaceId) {
          onStoreChange();
        }
      });
    },
    [qc, workspaceId, trackPublishResponsePause, trackWorkspacePause],
  );
  const cachedDetail = useSyncExternalStore(
    subscribeCachedDetail,
    () =>
      trackPublishResponsePause && !trackWorkspacePause
        ? qc.getQueryData<Workspace>(queryKeys.workspaces.detail(workspaceId))
        : undefined,
  );
  const pendingPauseToken = useSyncExternalStore(
    subscribePendingPauseTokens,
    () => (trackPublishResponsePause ? (getPendingPauseToken(workspaceId) ?? null) : null),
  );
  const workspaceDetail = trackWorkspacePause
    ? workspaceQuery.isPlaceholderData
      ? undefined
      : workspaceQuery.data
    : cachedDetail;
  useEffect(() => {
    if (workspaceDetail !== undefined) {
      deletePendingPauseToken(workspaceId);
    }
  }, [workspaceDetail, workspaceId]);
  const autoPublishPaused = trackWorkspacePause
    ? workspaceDetail !== undefined
      ? Boolean(workspaceDetail.auto_publish_paused)
      : pendingPauseToken !== null
    : false;
  const showAutoPublishPausedHint = autoPublishPaused;
  const autoPublishPauseToken = trackPublishResponsePause
    ? workspaceDetail !== undefined
      ? (workspaceDetail.auto_publish_pause_token ?? null)
      : pendingPauseToken
    : null;
  const autoPublishPauseNotice = trackPublishResponsePause ? pauseNotice : null;

  const busy =
    publishingMonitor
    || switchingMode
    || downgradingToOwn
    || updatingKeep
    || unshare.isPending
    || keepUpdated.isPending;
  useEffect(() => {
    onBusy(busy);
  }, [busy, onBusy]);

  const shared = !!artifact?.shared;
  const monitorPublished = !!activeShare;
  const status = statusQuery.data;
  const statusRefusal = refusalIn(statusQuery.error);
  const statusFailure = statusRefusal?.kind === 'unavailable' ? t('publish:unavailable')
    : statusRefusal?.kind === 'needsComputer' ? t('publish:needsComputer') : null;
  const blocking = statusFailure ? null : statusRefusal;
  const listFailure = statusFailure ?? (scout.failed ? t('publish:unavailable') : null);
  const overCap = status?.over_cap ?? null;
  const attempt = (outcome?.kind === 'conflict' || outcome?.kind === 'refused') && statusQuery.dataUpdatedAt === outcome.statusAt
    ? outcome : null;
  const issue = statusQuery.isError ? blocking
    : publishIssue(status, attempt?.kind === 'refused' ? attempt.refusal : null);
  const files = attempt?.kind === 'conflict' ? attempt.files : status?.files ?? [];
  const drift = shared ? status?.drift ?? null : null;
  const added = new Set(drift?.added ?? []);
  const refreshing = statusQuery.isFetching || statusQuery.isPlaceholderData || changingList;
  const standing = useLinkStanding(workspaceId, {
    surface: 'file',
    linkOn: shared,
    audience: artifact?.audience,
    audiences: artifact?.audiences,
  });
  const { membersOnly, lockedOut } = standing;
  const blocked = standing.state !== 'open';
  const effectiveTitle =
    titleDraft ?? activeShare?.title ?? name.replace(/\.html?$/i, '');
  const effectiveCategory: MonitorCategory = categoryDraft ?? existingMonitor?.category ?? 'other';
  const publicLinksAllowed = useMonitorPublicAllowed(workspaceId);
  const externalNeedsDowngrade =
    !unshareOnly && isExternal && Boolean(activeShare && activeShare.visibility !== 'own');
  const canChangeShareMode =
    !unshareOnly
    && !blocked
    && !lockedOut
    && !isIdentityBlocked
    && !externalNeedsDowngrade
    && (isExternal ? (!activeShare || activeShare.visibility === 'own') : identity.canActAsOwner)
    && monitorStateReady;
  const isModeSwitching = Boolean(
    isHtmlPage
    && canChangeShareMode
    && activeShare
    && effectiveAsDashboard !== currentIsMonitor,
  );
  const rawVisibility: MonitorVisibility | null =
    publicReselectRequired && visibilityDraft === null
      ? null
      : (visibilityDraft ?? activeShare?.visibility ?? 'own');
  const effectiveVisibility = resolveEffectiveMonitorVisibility({
    visibility: rawVisibility,
    isExternal,
    isAdmin,
    publicAllowed: publicLinksAllowed,
  });
  const effectiveMembers = membersDraft ?? activeShare?.member_user_ids ?? [];
  const keepOn = isExternal
    ? false
    : (keepDraft ?? activeShare?.keep_updated ?? !!artifact?.keep_updated);

  const companyMembersQuery = useQuery<CompanyMemberOption[]>({
    queryKey: queryKeys.daltonMonitors.companyMembers(),
    queryFn: listCompanyMembers,
    enabled: !unshareOnly && identity.status === 'ready' && !isExternal && identity.canActAsOwner && effectiveVisibility === 'members',
    staleTime: 60_000,
  });

  const membersInvalid = effectiveVisibility === 'members' && effectiveMembers.length === 0;
  const listReady =
    !!status
    && !overCap
    && !refreshing
    && !statusQuery.isError
    && !scout.holding
    && monitorStateReady;
  const canPublish =
    !unshareOnly
    && !isModeSwitching
    && !lockedOut
    && !isIdentityBlocked
    && !externalNeedsDowngrade
    && effectiveVisibility !== null
    && (isExternal ? effectiveVisibility === 'own' : identity.canActAsOwner)
    && !!artifact
    && listReady
    && files.length > 0
    && !busy
    && !membersInvalid;
  const canSwitchMode = Boolean(isModeSwitching && !!artifact && !busy);
  const recordFailed = !!owned.error;
  const href = currentIsMonitor && existingMonitor
    ? monitorShareUrl(existingMonitor.slug, existingMonitor.visibility)
    : artifact
      ? shareLinkHref(artifact.code)
      : '';
  const copied = currentIsMonitor && existingMonitor ? copiedPermalink : (!!artifact && copiedCode === artifact.code);
  const canCopyLink =
    !unshareOnly
    && identity.status === 'ready'
    && !identity.isConfirming
    && identity.canActAsOwner
    && !isExternal;

  const failed = (err: unknown, fallback: string) => {
    console.error('[WorkspacePublishReview] Request failed:', err);
    if (isForbiddenError(err)) {
      void identity.revalidate();
    }
    const description =
      isForbiddenError(err) && apiErrorDetail(err) != null
        ? formatApiErrorDetail(err)
        : fallback;
    toast({ description, variant: 'destructive' });
  };

  const changeFailed = (changed: Artifact, err: unknown) => {
    if (!isSharingChanged(err)) return failed(err, t('publish:changeFailed'));
    refreshArtifactRecord(qc, { artifactId: changed.artifact_id, workspaceId: changed.workspace_id, kind: changed.kind });
    void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
    setOutcome({ kind: 'sharingChanged' });
  };

  const executeMonitorPublish = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (existingMonitorPending || existingMonitorFailed) return;
    if (!artifact || !canPublish || effectiveVisibility === null) return;
    if (latest.isExternal) {
      if (activeShare && activeShare.visibility !== 'own') return;
      if (effectiveVisibility !== 'own') return;
    } else if (!latest.canActAsOwner) {
      return;
    }
    if (effectiveVisibility === 'public' && (!latest.canPublishPublic || !publicLinksAllowed)) return;
    const loads = pageLoadsOf(artifact.workspace_id ?? workspaceId, artifact.path);
    const statusAt = statusQuery.dataUpdatedAt;
    setOutcome(null);
    setPauseNotice(null);
    setPublishingMonitor(true);
    try {
      const commonPayload = {
        workspace_id: workspaceId,
        path: artifact.path,
        visibility: effectiveVisibility,
        member_user_ids: effectiveVisibility === 'members' ? effectiveMembers : [],
        keep_updated: latest.isExternal || !latest.canActAsOwner ? false : keepOn,
        label: label.trim() || null,
        files: files.map((f) => f.path),
        loaded: loads.now,
        earlier: loads.earlier,
        page_sha256: status?.page_sha256 ?? undefined,
        shown: linkShown(artifact),
        ...(trackPublishResponsePause && autoPublishPauseToken
          ? { confirm_pause_token: autoPublishPauseToken }
          : {}),
      };
      let result: {
        cut?: boolean;
        publishedSeq: number;
        auto_publish_paused?: boolean;
        auto_publish_pause_token?: string | null;
        auto_publish_pause_notice?: string | null;
      };
      const hadExistingShare = Boolean(activeShare);
      if (effectiveAsDashboard) {
        const monitorRes = await publishMonitor({
          ...commonPayload,
          title: effectiveTitle.trim() || name,
          category: effectiveCategory,
          ...(existingMonitor ? { expected_acl_revision: existingMonitor.acl_revision } : {}),
        });
        qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), monitorRes.monitor);
        qc.setQueryData(queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id), null);
        result = { ...monitorRes, publishedSeq: monitorRes.monitor.published_seq };
      } else {
        const docRes = await shareDocument(commonPayload);
        qc.setQueryData(
          queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id),
          docRes.document,
        );
        if (isHtmlPage) {
          qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), null);
        }
        result = { ...docRes, publishedSeq: docRes.document.published_seq };
      }
      clearDrafts();
      void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
      if (trackPublishResponsePauseRef.current) {
        const detailKey = queryKeys.workspaces.detail(workspaceId);
        const paused = Boolean(result.auto_publish_paused);
        const token = paused ? (result.auto_publish_pause_token ?? null) : null;
        const notice = paused ? (result.auto_publish_pause_notice ?? null) : null;
        await qc.cancelQueries({ queryKey: detailKey, exact: true });
        if (trackPublishResponsePauseRef.current) {
          setPauseNotice(notice);
          let mergedDetail = false;
          qc.setQueryData<Workspace>(detailKey, (old) => {
            if (!old) return old;
            mergedDetail = true;
            return {
              ...old,
              auto_publish_paused: paused,
              auto_publish_pause_token: token,
            };
          });
          qc.setQueriesData<WorkspacesResponse | undefined>(
            { queryKey: queryKeys.workspaces.lists() },
            (old) => {
              if (!old?.workspaces) return old;
              let matched = false;
              const workspaces = old.workspaces.map((row) => {
                if (row.workspace_id !== workspaceId) return row;
                matched = true;
                return {
                  ...row,
                  auto_publish_paused: paused,
                  auto_publish_pause_token: token,
                };
              });
              return matched ? { ...old, workspaces } : old;
            },
          );
          if (mergedDetail) {
            deletePendingPauseToken(workspaceId);
          } else if (token) {
            setPendingPauseToken(qc, workspaceId, token);
          } else {
            deletePendingPauseToken(workspaceId);
          }
          void qc.invalidateQueries({ queryKey: detailKey, exact: true });
          void qc.invalidateQueries({ queryKey: queryKeys.workspaces.lists() });
        }
      }
      if (result.cut === false) {
        setOutcome({ kind: 'unchanged', seq: result.publishedSeq });
      } else {
        toast({
          description: effectiveAsDashboard
            ? t('monitors:dialog.publishedToast')
            : hadExistingShare
              ? t('monitors:dialog.sharedDocumentUpdatedToast')
              : t('monitors:dialog.sharedDocumentCreatedToast'),
        });
      }
    } catch (err) {
      if (isSharingChanged(err)) return changeFailed(artifact, err);
      const changed = filesChangedIn(err);
      if (changed) {
        setOutcome({ kind: 'conflict', files: changed, statusAt });
        void qc.invalidateQueries({ queryKey: queryKeys.artifacts.status(artifact.artifact_id) });
        return;
      }
      const ref = refusalIn(err);
      if (ref) {
        setOutcome({ kind: 'refused', refusal: ref, statusAt });
        void qc.invalidateQueries({ queryKey: queryKeys.artifacts.status(artifact.artifact_id) });
        return;
      }
      failed(err, t('publish:failed'));
    } finally {
      setPublishingMonitor(false);
    }
  };

  const handleVisibilityChange = (val: MonitorVisibility) => {
    setVisibilityDraft(val);
    setPublicReselectRequired(false);
  };

  const executeSwitchShareMode = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (existingMonitorPending || existingMonitorFailed) return;
    if (!artifact || !activeShare || !isModeSwitching || busy) return;
    if (latest.isExternal) {
      if (activeShare.visibility !== 'own') return;
    } else if (!latest.canActAsOwner) {
      return;
    }
    setOutcome(null);
    setSwitchingMode(true);
    try {
      const res = await switchShareMode({
        artifact_id: artifact.artifact_id,
        as_monitor: effectiveAsDashboard,
      });
      if (res.mode === 'document' && res.document) {
        qc.setQueryData(
          queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id),
          res.document,
        );
        qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), null);
      } else if (res.mode === 'monitor' && res.monitor) {
        qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), res.monitor);
        qc.setQueryData(
          queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id),
          null,
        );
      }
      clearDrafts();
      void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
      const codesToInvalidate = new Set<string>(
        [
          existingSharedDoc?.artifact_code,
          existingMonitor?.artifact_code,
          res.document?.artifact_code,
          res.monitor?.artifact_code,
          artifact.code,
        ].filter((c): c is string => Boolean(c)),
      );
      for (const code of codesToInvalidate) {
        void qc.invalidateQueries({ queryKey: queryKeys.share.metadataOf(code) });
      }
      if (existingMonitor?.slug) {
        void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.detail(existingMonitor.slug) });
      }
      if (res.monitor?.slug && res.monitor.slug !== existingMonitor?.slug) {
        void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.detail(res.monitor.slug) });
      }
      toast({
        description:
          res.mode === 'monitor'
            ? t('monitors:dialog.switchedToDashboardToast')
            : t('monitors:dialog.switchedToRegularShareToast'),
      });
    } catch (err) {
      failed(err, t('monitors:dialog.switchModeFailed'));
    } finally {
      setSwitchingMode(false);
    }
  };

  const send = () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (existingMonitorPending || existingMonitorFailed) return;
    if (isModeSwitching) return;
    if (!artifact || !canPublish || effectiveVisibility === null) return;
    if (latest.isExternal) {
      if (activeShare && activeShare.visibility !== 'own') return;
      if (effectiveVisibility !== 'own') return;
    } else if (!latest.canActAsOwner) {
      return;
    }
    if (effectiveVisibility === 'public') {
      if (!latest.canPublishPublic || !publicLinksAllowed) return;
      setPublicConfirmOpen(true);
      return;
    }
    void executeMonitorPublish();
  };

  const downgradeToOwn = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (!artifact || !activeShare || busy) return;
    setDowngradingToOwn(true);
    try {
      if (currentIsMonitor && existingMonitor) {
        const res = await updateMonitor(existingMonitor.slug, { visibility: 'own', member_user_ids: [] });
        qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), res.monitor);
      } else if (existingSharedDoc) {
        const res = await updateSharedDocument(artifact.artifact_id, { visibility: 'own', member_user_ids: [] });
        qc.setQueryData(queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id), res.document);
      }
      setVisibilityDraft('own');
      setMembersDraft([]);
      void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
      void qc.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(workspaceId) });
      toast({ description: t('monitors:dialog.downgradedToOwnToast') });
    } catch (err) {
      failed(err, t('publish:changeFailed'));
    } finally {
      setDowngradingToOwn(false);
    }
  };

  const stop = () => {
    if (!artifact || busy) return;
    setOutcome((prev) => (prev?.kind === 'unchanged' ? null : prev));
    unshare.mutate(artifact.artifact_id, {
      onSuccess: () => {
        clearDrafts();
        setAwaitingStopRefresh(true);
        void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
        void qc.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(workspaceId) });
        void qc
          .invalidateQueries({ queryKey: queryKeys.daltonMonitors.all }, { cancelRefetch: false })
          .finally(() => {
            setAwaitingStopRefresh(false);
          });
      },
      onError: (err) => failed(err, t('publish:changeFailed')),
    });
  };

  const toggleKeep = () => {
    const latest = identity.getLatestIdentity();
    if (
      latest.isConfirming ||
      latest.status !== 'ready' ||
      latest.isExternal ||
      !latest.canActAsOwner
    ) {
      return;
    }
    if (!artifact || busy || !monitorStateReady) return;
    const prevKeepDraft = keepDraft;
    const next = !keepOn;
    if (existingSharedDoc) {
      setKeepDraft(next);
      setUpdatingKeep(true);
      void updateSharedDocument(artifact.artifact_id, { keep_updated: next })
        .then((res) => {
          qc.setQueryData(queryKeys.daltonMonitors.sharedDocumentByArtifact(artifact.artifact_id), res.document);
          setKeepDraft(null);
          void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
        })
        .catch((err) => {
          setKeepDraft(prevKeepDraft);
          failed(err, t('publish:changeFailed'));
        })
        .finally(() => {
          setUpdatingKeep(false);
        });
    } else if (existingMonitor) {
      setKeepDraft(next);
      setUpdatingKeep(true);
      void updateMonitor(existingMonitor.slug, { keep_updated: next })
        .then((res) => {
          qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifact.artifact_id), res.monitor);
          setKeepDraft(null);
          void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
        })
        .catch((err) => {
          setKeepDraft(prevKeepDraft);
          failed(err, t('publish:changeFailed'));
        })
        .finally(() => {
          setUpdatingKeep(false);
        });
    } else if (shared) {
      keepUpdated.mutate({ artifact, on: next }, { onError: (err) => changeFailed(artifact, err) });
    } else {
      setKeepDraft(next);
    }
  };

  const toggleMember = (memberId: string) => {
    const latest = identity.getLatestIdentity();
    if (
      busy ||
      latest.isConfirming ||
      latest.status !== 'ready' ||
      latest.isExternal ||
      !latest.canActAsOwner
    ) {
      return;
    }
    const next = effectiveMembers.includes(memberId)
      ? effectiveMembers.filter((id) => id !== memberId)
      : [...effectiveMembers, memberId];
    setMembersDraft(next);
  };

  const close = () => {
    if (!busy) onClose();
  };

  const copyCurrentLink = () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || latest.isExternal || !latest.canActAsOwner) return;
    if (currentIsMonitor && existingMonitor) {
      void copyMonitorShareLink(monitorShareUrl(existingMonitor.slug, existingMonitor.visibility), setCopiedPermalink, t('filePanel:shareLinkFailed'));
      return;
    }
    if (artifact) void copy(artifact.code);
  };

  const legacyRefused = shared && !!artifact?.legacy_refused;
  const publishStatus = resolvePublishStatus({
    unshareOnly,
    standingPaused: standing.state === 'paused',
    effectiveVisibility,
    activeShare,
    shared,
    legacyRefused,
    membersOnly,
    latestSeq,
    visitorsAt,
    statusChanged: status?.changed,
    hasVisibilityDraft: visibilityDraft !== null,
  });
  const stateHint = publishStatus.hintKind === 'paused'
    ? t('org:organization.share.pausedShort', { whoMid: setterName(RULE.publicLinks).mid })
    : publishStatus.hintKind === 'orgMembers'
      ? orgT('org:organization.share.fileMembersHint')
      : t(publishStatus.hintKey ?? 'publish:privateHint', publishStatus.hintParams);

  const listHeading = !monitorPublished && !shared
    ? t('publish:filesPublish', { count: files.length })
    : t('publish:filesUpdate', { count: files.length });

  return (
    <>
      {scout.element}
      <DialogTitle className="flex min-w-0 text-base font-semibold pr-6" style={{ color: 'var(--color-text-primary)' }} title={name}>
        <span className="truncate">{t('publish:title', { file: name })}</span>
      </DialogTitle>
      <DialogDescription className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
        {effectiveAsDashboard ? t('monitors:dialog.descriptionDashboard') : t('publish:description')}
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
              variant="outline"
              size="sm"
              className="h-9 md:h-6 px-2 text-xs"
              onClick={() => void identity.revalidate()}
            >
              {t('common.retry')}
            </Button>
          </div>
        )}
        {!unshareOnly && existingMonitorFailed && (
          <div
            role="alert"
            className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-warning)' }}
          >
            <span>{t('monitors:loadFailed')}</span>
            <Button
              variant="outline"
              size="sm"
              className="h-9 md:h-6 px-2 text-xs"
              onClick={() => {
                if (existingSharedDocQuery.isError) void existingSharedDocQuery.refetch();
                if (isHtmlPage && existingMonitorQuery.isError) void existingMonitorQuery.refetch();
              }}
              disabled={existingShareFetching}
            >
              {t('common.retry')}
            </Button>
          </div>
        )}

        {canCopyLink && !isModeSwitching && (
        <div className="flex items-center gap-2">
          <div
            className="flex-1 flex items-center px-3 py-2 rounded-md text-xs min-w-0"
            style={{ backgroundColor: 'var(--color-bg-input)', color: 'var(--color-text-secondary)' }}
          >
            <span className="truncate font-mono" data-selectable>
              {href || (recordFailed ? t('publish:linkFailed') : '…')}
            </span>
          </div>
          {recordFailed ? (
            <Button variant="outline" size="sm" className="text-xs" onClick={owned.retry} disabled={owned.fetching}>
              {t('common.retry')}
            </Button>
          ) : (
            <Button
              variant="outline"
              size="sm"
              className="gap-1.5 text-xs"
              onClick={copyCurrentLink}
              disabled={!artifact || isIdentityBlocked}
            >
              {copied
                ? <Check className="h-3.5 w-3.5" style={{ color: 'var(--color-success)' }} />
                : <Copy className="h-3.5 w-3.5" />}
              {copied ? t('publish:copied') : t('publish:copy')}
            </Button>
          )}
        </div>
        )}

        {!unshareOnly && (
          <div className="flex flex-col gap-3 rounded-lg border p-3" style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-bg-card)' }}>
            {isHtmlPage && (
              <CheckboxChoice
                checked={effectiveAsDashboard}
                onCheckedChange={(checked) => setAsDashboardDraft(checked)}
                disabled={busy || !canChangeShareMode}
                size="md"
                className="items-start gap-2.5"
                markClassName="mt-0.5"
              >
                <span className="flex min-w-0 flex-col gap-0.5">
                  <span className="text-sm font-medium leading-snug" style={{ color: 'var(--color-text-primary)' }}>
                    {t('monitors:dialog.asDashboard')}
                  </span>
                  <span className="text-xs leading-snug" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('monitors:dialog.asDashboardHint')}
                  </span>
                </span>
              </CheckboxChoice>
            )}

            {isModeSwitching ? (
              <p className="text-xs" role="status" style={{ color: 'var(--color-text-secondary)' }}>
                {t('monitors:dialog.switchModeHint')}
              </p>
            ) : (
              <>
            {isHtmlPage && effectiveAsDashboard && (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
                  {t('monitors:dialog.titleField')}
                </span>
                <Input
                  value={effectiveTitle}
                  onChange={(e) => setTitleDraft(e.target.value)}
                  placeholder={t('monitors:dialog.titlePlaceholder')}
                  maxLength={300}
                  disabled={busy || awaitingStopRefresh || isIdentityBlocked || externalNeedsDowngrade}
                  className="h-9 sm:h-8 sm:text-xs bg-(--color-bg-input) border-(--color-border-muted) text-(--color-text-primary)"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
                  {t('monitors:dialog.categoryField')}
                </span>
                <Select
                  value={effectiveCategory}
                  onChange={(e) => setCategoryDraft(e.target.value as MonitorCategory)}
                  disabled={busy || awaitingStopRefresh || isIdentityBlocked || externalNeedsDowngrade}
                  className="h-9 sm:h-8"
                  style={{ fontSize: '0.75rem' }}
                >
                  {MONITOR_CATEGORIES.map((cat) => (
                    <option key={cat} value={cat}>
                      {t(`monitors:categories.${cat}`)}
                    </option>
                  ))}
                </Select>
              </label>
            </div>
            )}

            <MonitorVisibilityFields
              value={effectiveVisibility}
              onChange={handleVisibilityChange}
              selectedMembers={effectiveMembers}
              onToggleMember={toggleMember}
              companyMembers={companyMembersQuery.data ?? []}
              companyMembersLoading={companyMembersQuery.isLoading}
              isExternal={isExternal}
              isAdmin={isAdmin}
              publicAllowed={publicLinksAllowed}
              disabled={busy || awaitingStopRefresh || isIdentityBlocked || externalNeedsDowngrade}
              isMobile={isMobile}
              visibilityGridTestId="publish-visibility-grid"
              showExternalOwnHint={!externalNeedsDowngrade}
              membersInvalid={membersInvalid}
              visibilityNotices={
                <>
                  {externalNeedsDowngrade && (
                    <div
                      role="note"
                      className="flex flex-col gap-2 rounded-md border px-2.5 py-2 text-xs"
                      style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-warning)' }}
                    >
                      <p>{t('monitors:dialog.externalDowngradeNotice')}</p>
                      <div>
                        <Button
                          variant="outline"
                          size="sm"
                          className="h-9 md:h-7 gap-1.5 px-2.5 text-xs"
                          onClick={() => void downgradeToOwn()}
                          disabled={busy || isIdentityBlocked}
                        >
                          {downgradingToOwn && <Loader size={12} style={{ color: 'inherit' }} />}
                          {t('monitors:dialog.downgradeToOwn')}
                        </Button>
                      </div>
                    </div>
                  )}
                  {publicReselectRequired && effectiveVisibility === null && (
                    <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                      {t('monitors:dialog.adminDowngradedReselectHint')}
                    </p>
                  )}
                  {identity.isInternal && !isAdmin && !publicReselectRequired && activeShare?.visibility === 'public' && effectiveVisibility === null && (
                    <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                      {t('monitors:dialog.nonAdminPublicDowngradeHint')}
                    </p>
                  )}
                </>
              }
            />
              </>
            )}
          </div>
        )}

        {!isModeSwitching && (
        <div
          className="flex flex-col rounded-lg border divide-y"
          style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-bg-card)' }}
        >
          <div className="flex items-center justify-between gap-3 px-3 py-2.5">
            <div className="flex items-center gap-2 min-w-0">
              {publishStatus.showLinkIcon
                ? <Link2 className="h-4 w-4 shrink-0" style={{ color: 'var(--color-accent-primary)' }} />
                : <Lock className="h-4 w-4 shrink-0" style={{ color: 'var(--color-text-tertiary)' }} />}
              <div className="flex flex-col min-w-0">
                <span className="text-sm font-medium" style={{ color: 'var(--color-text-primary)' }}>
                  {t(publishStatus.titleKey, publishStatus.titleParams)}
                </span>
                <span className="text-xs" style={{ color: legacyRefused ? 'var(--color-warning)' : 'var(--color-text-tertiary)' }}>
                  <span>{stateHint}</span>
                  {publishStatus.publishedVersionSeq !== null && (
                    <>
                      <span> · </span>
                      <span>{t('publish:publishedAt', { seq: publishStatus.publishedVersionSeq })}</span>
                    </>
                  )}
                </span>
                {publishStatus.pendingHintKey && (
                  <span className="text-xs" data-testid="publish-status-pending" style={{ color: 'var(--color-accent-primary)' }}>
                    {t('publish:afterSave', { hint: t(publishStatus.pendingHintKey) })}
                  </span>
                )}
              </div>
            </div>
            {canStopDaltonShare({ shared, activeShare, existingSharedDoc }) && (
              <Button
                variant="outline"
                size="sm"
                className="h-9 md:h-7 shrink-0 gap-1.5 px-2.5 text-xs"
                onClick={stop}
                disabled={busy || lockedOut}
              >
                {unshare.isPending && <Loader size={12} style={{ color: 'inherit' }} />}
                {t('publish:unshare')}
              </Button>
            )}
          </div>
          {!unshareOnly && !isExternal && identity.canActAsOwner && !blocked && (
          <div
            className="flex flex-col gap-1.5 px-3 py-2.5"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <div className="flex items-center justify-between gap-3">
              <div className="flex flex-col min-w-0">
                <span className="text-sm" style={{ color: 'var(--color-text-primary)' }}>
                  {t('monitors:dialog.keepUpdated')}
                </span>
                <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('monitors:dialog.keepUpdatedHint')}
                </span>
              </div>
              {keepUpdated.isPending
                ? <Loader size={16} className="text-(--color-text-tertiary)" />
                : (
                  <ToggleSwitch
                    checked={keepOn}
                    onChange={toggleKeep}
                    disabled={!artifact || busy || isIdentityBlocked || !monitorStateReady || isExternal || !identity.canActAsOwner || (shared && lockedOut)}
                    ariaLabel={t('monitors:dialog.keepUpdated')}
                  />
                )}
            </div>
            {showAutoPublishPausedHint && (
              <p className="text-xs" role="status" style={{ color: 'var(--color-warning)' }}>
                {t('monitors:dialog.autoPublishPausedHint', {
                  action: monitorPublished ? t('publish:update') : t('publish:publish'),
                })}
              </p>
            )}
          </div>
          )}
        </div>
        )}

        {!isModeSwitching && (
          <>
        <LinkRuleNote note={standing.note} />

        {!unshareOnly && latestSeq > 0 && <VersionList artifactId={artifact?.artifact_id} />}

        {autoPublishPauseNotice && (
          <p className="text-xs" role="status" style={{ color: 'var(--color-warning)' }}>
            {autoPublishPauseNotice}
          </p>
        )}
        {outcome?.kind === 'conflict' && (
          <p className="text-xs" role="status" style={{ color: 'var(--color-warning)' }}>
            {t('publish:filesChanged')}
          </p>
        )}
        {outcome?.kind === 'sharingChanged' && (
          <p className="text-xs" role="status" style={{ color: 'var(--color-warning)' }}>
            {t('publish:sharingChanged')}
          </p>
        )}
        {outcome?.kind === 'unchanged' && (
          <p className="text-xs" role="status" style={{ color: 'var(--color-text-tertiary)' }}>
            {t('publish:unchanged', { seq: outcome.seq })}
          </p>
        )}
        {added.size > 0 && (
          <p
            className="rounded-lg border px-3 py-2.5 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-warning-soft)', color: 'var(--color-text-primary)' }}
          >
            {t('publish:driftAdded', { count: added.size })}
          </p>
        )}
        {outcome?.kind === 'refused' && !attempt && listReady && (
          <p className="text-xs text-(--color-warning)" role="status">{t('publish:failed')}</p>
        )}
        {issue && artifact && (
          <PublishWarning
            issue={issue}
            artifact={artifact}
            otherLink={!!status?.shared_on_other_auto_link}
            canAsk={!blocked && !lockedOut && !recordFailed && !unshareOnly && !isIdentityBlocked && !isExternal && identity.canActAsOwner}
            canLeaveOut={!!overCap && files.some((f) => f.optional)}
            disabled={busy || refreshing || (issue.kind === 'root' && !listReady)}
            onClose={close}
          />
        )}

        {!unshareOnly && !recordFailed && !blocking && !blocked && (
          <ReviewList
            artifactId={artifact?.artifact_id ?? ''}
            heading={status ? listHeading : null}
            status={status}
            files={files}
            added={added}
            failure={listFailure}
            locked={busy || isIdentityBlocked || isExternal || !identity.canActAsOwner}
            renderRow={(row) => (
              <WorkspaceFileRow
                key={row.entry.path}
                {...row}
                identity={identity}
                onLeftOutError={(err) => failed(err, t('publish:leftOutFailed'))}
              />
            )}
            failed={statusQuery.isError || scout.failed}
            fetching={statusQuery.isFetching}
            onRetry={() => (scout.failed ? scout.retry() : void statusQuery.refetch())}
          />
        )}

        {!unshareOnly && !blocked && (
        <label className="flex flex-col gap-1.5">
          <span className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
            {t('publish:label')}
          </span>
          <Input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                send();
              }
            }}
            maxLength={LABEL_MAX}
            placeholder={t('publish:labelPlaceholder')}
            disabled={busy || !artifact}
            className="h-8 sm:text-xs bg-(--color-bg-input) border-(--color-border-muted) text-(--color-text-primary)"
          />
        </label>
        )}
          </>
        )}

        <div className="flex items-center justify-between gap-3 pt-1">
          {!unshareOnly && !isModeSwitching && activeShare && href && identity.status === 'ready' && !identity.isConfirming && identity.canActAsOwner && !isExternal ? (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => {
                const latest = identity.getLatestIdentity();
                if (latest.isConfirming || latest.status !== 'ready' || latest.isExternal || !latest.canActAsOwner) {
                  e.preventDefault();
                }
              }}
              className="flex items-center gap-1.5 text-xs hover:underline"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              <ExternalLink className="h-3.5 w-3.5" />
              {t('monitors:openInNewWindow')}
            </a>
          ) : <span />}
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" onClick={close} disabled={busy}>
              {t('common.close')}
            </Button>
            {isModeSwitching ? (
              <Button size="sm" className="gap-1.5" onClick={() => void executeSwitchShareMode()} disabled={!canSwitchMode}>
                {switchingMode && <Loader size={14} style={{ color: 'inherit' }} />}
                {effectiveAsDashboard
                  ? t('monitors:dialog.switchToDashboard')
                  : t('monitors:dialog.switchToRegularShare')}
              </Button>
            ) : !unshareOnly && !blocked && (
              <Button size="sm" className="gap-1.5" onClick={send} disabled={!canPublish}>
                {publishingMonitor && <Loader size={14} style={{ color: 'inherit' }} />}
                {monitorPublished ? t('publish:update') : t('publish:publish')}
              </Button>
            )}
          </div>
        </div>
      </div>

      <ConfirmDialog
        open={publicConfirmOpen}
        onOpenChange={setPublicConfirmOpen}
        title={t('monitors:dialog.publicConfirmTitle')}
        message={t('monitors:dialog.publicConfirmMessage')}
        confirmLabel={t('monitors:dialog.publicConfirmButton')}
        confirmDisabled={isIdentityBlocked || busy}
        onConfirm={executeMonitorPublish}
      />
    </>
  );
}
