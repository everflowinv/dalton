/* eslint-disable react-refresh/only-export-components */
import React, { useCallback, useContext, useState } from 'react';
import {
  QueryClient,
  QueryClientContext,
  useQuery,
  type QueryClient as QueryClientType,
} from '@tanstack/react-query';
import { UNSAFE_LocationContext, useNavigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Folder, Send, Users } from 'lucide-react';
import { api } from '@/api/client';
import { isForbiddenError, isNotFoundError } from '@/api/errors';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
// Direct module imports: the primitives barrel also re-exports the
// confirm dialog, which would pull its animation library onto first load.
import { TOOLBAR_CHIP_CLASS, toolbarChipStyle } from '@/components/dalton/primitives/DaltonToolbarPill';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useLocale } from '@/hooks/useLocale';
import { useUser } from '@/hooks/useUser';
import { shortMonthDay } from '@/lib/format';
import { canWriteColleagueWorkspace } from '@/lib/dalton/navPermissions';
import { queryKeys } from '@/lib/queryKeys';
import { cachedHomeRow, workspaceDetailQuery } from '@/pages/ChatAgent/utils/workspaceQueries';
import { cn } from '@/lib/utils';

const FALLBACK_QUERY_CLIENT: QueryClientType = new QueryClient({
  defaultOptions: {
    queries: {
      enabled: false,
      retry: false,
    },
  },
});

export interface TeamWorkspaceItem {
  workspace_id: string;
  user_id: string;
  owner_name: string;
  owner_email: string;
  name: string;
  description?: string | null;
  status?: string;
  is_home?: boolean;
  shared?: boolean;
  updated_at?: string | null;
  last_activity_at?: string | null;
  created_at?: string | null;
}

export interface TeamMemberGroup {
  user_id: string;
  email: string;
  display_name: string;
  name?: string;
  avatar_url?: string | null;
  workspaces: TeamWorkspaceItem[];
}

export interface TeamWorkspacesResponse {
  members: TeamMemberGroup[];
  caller_tier?: 'admin' | 'internal' | 'external';
}

export async function fetchTeamWorkspaces(): Promise<TeamWorkspacesResponse> {
  const { data } = await api.get<TeamWorkspacesResponse>('/api/v1/dalton/workspaces/team');
  return {
    members: Array.isArray(data?.members) ? data.members : [],
    caller_tier: data?.caller_tier,
  };
}

export function useTeamWorkspaces(enabled = true) {
  const contextClient = useContext(QueryClientContext);
  const queryClient = contextClient ?? FALLBACK_QUERY_CLIENT;
  const identity = useCallerIdentity({ enabled });
  const { hasCapability } = useCapabilities({ enabled });
  return useQuery(
    {
      queryKey: queryKeys.workspaces.team(),
      queryFn: fetchTeamWorkspaces,
      enabled:
        enabled &&
        Boolean(contextClient) &&
        !identity.isPlatform &&
        (isDaltonAuth || identity.isMultiUserAuth) &&
        identity.isInternal &&
        hasCapability('colleague_sharing'),
      staleTime: 60_000,
      retry: false,
    },
    queryClient,
  );
}

export interface ColleagueWorkspaceState {
  /** True only when the workspace is confirmed to belong to another user. */
  isColleague: boolean;
  /** True when the caller cannot write (identity/detail loading, external/unknown on colleague workspace, or access lost). */
  isUnavailable: boolean;
  /** True while ownership/user queries needed to confirm this workspace are still in flight. */
  isPending?: boolean;
  /** True when the server denied access (403/404 or `can_write === false`). */
  accessLost: boolean;
  /** Single gate for whether the caller may comment in this workspace. */
  canComment: boolean;
  ownerName: string | null;
  ownerEmail: string | null;
  callerTier?: 'admin' | 'internal' | 'external' | string | null;
}

/**
 * Single source of truth for colleague workspace identity, owner label, and
 * write availability. Team list cache provides navigation/display metadata only;
 * write access on a colleague workspace requires confirmed internal/admin
 * identity AND workspace detail returning `can_write === true`.
 */
export function useColleagueWorkspace(
  workspaceId: string | null | undefined,
  workspaceRecord?: {
    user_id?: string | null;
    name?: string | null;
    can_write?: boolean | null;
  } | null,
): ColleagueWorkspaceState {
  const { t } = useTranslation();
  const locationCtx = useContext(UNSAFE_LocationContext);
  const location = locationCtx?.location ?? null;
  const contextClient = useContext(QueryClientContext);
  const queryClient = contextClient ?? FALLBACK_QUERY_CLIENT;
  const active = Boolean(workspaceId) && isDaltonAuth;
  const identity = useCallerIdentity({ enabled: active });
  const { user: currentUser, isLoading: userLoading, isError: userError } = useUser({ enabled: active });
  const { data: teamData } = useTeamWorkspaces(active);
  // DALTON-HOOK(team-sharing): subscribe to workspace detail when callers omit workspaceRecord
  // or when the passed record lacks `can_write` on a colleague workspace.
  const cachedHome = contextClient ? cachedHomeRow(queryClient, workspaceId) ?? null : null;
  const teamMatchedBeforeDetail = Boolean(
    workspaceId &&
      teamData?.members?.some((m) => m.workspaces.some((ws) => ws.workspace_id === workspaceId)),
  );
  const passedLacksWriteFlag =
    workspaceRecord?.can_write === undefined &&
    (teamMatchedBeforeDetail ||
      Boolean(workspaceRecord?.user_id && currentUser?.user_id && workspaceRecord.user_id !== currentUser.user_id));
  const shouldFetchDetail =
    active && Boolean(contextClient) && (!workspaceRecord || passedLacksWriteFlag) && !cachedHome?.user_id;
  const { data: queriedWorkspaceRecord, error: detailError, isPending: detailPending } = useQuery(
    {
      ...workspaceDetailQuery(workspaceId ?? ''),
      enabled: shouldFetchDetail,
      retry: false,
    },
    queryClient,
  );
  const callerTier = identity.isPlatform
    ? null
    : identity.status === 'ready'
      ? identity.tier
      : 'unknown';

  if (!isDaltonAuth || !workspaceId) {
    return {
      isColleague: false,
      isUnavailable: false,
      isPending: false,
      accessLost: false,
      canComment: true,
      ownerName: null,
      ownerEmail: null,
      callerTier,
    };
  }

  const cachedDetail = contextClient
    ? queryClient.getQueryData<{
        user_id?: string | null;
        name?: string | null;
        can_write?: boolean | null;
      }>(queryKeys.workspaces.detail(workspaceId)) ?? null
    : null;
  const resolvedWorkspaceRecord =
    queriedWorkspaceRecord?.can_write !== undefined
      ? queriedWorkspaceRecord
      : workspaceRecord?.can_write !== undefined
        ? workspaceRecord
        : cachedDetail?.can_write !== undefined
          ? cachedDetail
          : workspaceRecord ?? queriedWorkspaceRecord ?? cachedHome ?? cachedDetail;

  const navState = (location?.state ?? null) as {
    teamOwnerName?: string;
    teamOwnerEmail?: string;
  } | null;

  const detailState = contextClient
    ? queryClient.getQueryState(queryKeys.workspaces.detail(workspaceId))
    : undefined;
  const activeError = detailError ?? detailState?.error ?? null;
  const accessLostByError =
    activeError !== null && (isNotFoundError(activeError) || isForbiddenError(activeError));
  const accessLost = accessLostByError || resolvedWorkspaceRecord?.can_write === false;

  const identityReady = identity.isPlatform || (identity.status === 'ready' && !identity.isConfirming);
  const canWriteIfColleague =
    !accessLost &&
    (identity.isPlatform
      ? resolvedWorkspaceRecord?.can_write === true
      : canWriteColleagueWorkspace({
          callerTier,
          canWrite: resolvedWorkspaceRecord?.can_write,
          isConfirming: identity.isConfirming,
        }));

  const members = teamData?.members ?? [];
  const wsOwnerId = resolvedWorkspaceRecord?.user_id ?? null;
  const currentUserId = currentUser?.user_id ?? null;
  const matchedMember = wsOwnerId ? members.find((m) => m.user_id === wsOwnerId) : undefined;

  // Prefer the workspace detail's owner over cached team list membership.
  if (wsOwnerId && currentUserId) {
    if (wsOwnerId !== currentUserId) {
      const display =
        matchedMember?.display_name ||
        matchedMember?.email ||
        navState?.teamOwnerName ||
        wsOwnerId;
      const isUnavailable = !canWriteIfColleague;
      return {
        isColleague: true,
        isUnavailable,
        accessLost,
        canComment: !isUnavailable,
        ownerName: display,
        ownerEmail: matchedMember?.email || navState?.teamOwnerEmail || null,
        callerTier,
      };
    }
    return {
      isColleague: false,
      isUnavailable: accessLost,
      accessLost,
      canComment: !accessLost && (identity.isPlatform || (identityReady && (identity.canActAsOwner || identity.isExternal))),
      ownerName: null,
      ownerEmail: null,
      callerTier,
    };
  }

  for (const member of members) {
    const matched = member.workspaces.find((ws) => ws.workspace_id === workspaceId);
    if (matched) {
      const display =
        member.display_name ||
        matched.owner_name ||
        member.email ||
        matched.owner_email ||
        t('dalton.sharing.colleagueFallback');
      const isUnavailable = !canWriteIfColleague;
      return {
        isColleague: true,
        isUnavailable,
        accessLost,
        canComment: !isUnavailable,
        ownerName: display,
        ownerEmail: member.email || matched.owner_email || null,
        callerTier,
      };
    }
  }

  if (accessLost) {
    return {
      isColleague: Boolean(navState?.teamOwnerName),
      isUnavailable: true,
      accessLost: true,
      canComment: false,
      ownerName: navState?.teamOwnerName || null,
      ownerEmail: navState?.teamOwnerEmail || null,
      callerTier,
    };
  }

  // Fail closed for writes while ownership/user is still loading, without
  // flagging `isColleague` so an owner never flashes a colleague banner.
  // Once the query settles with an error, `isPending` turns false.
  const isPending =
    active &&
    Boolean(contextClient) &&
    activeError === null &&
    !userError &&
    ((shouldFetchDetail && detailPending) || (!currentUserId && userLoading));
  return {
    isColleague: false,
    isUnavailable: true,
    isPending,
    accessLost: false,
    canComment: false,
    ownerName: null,
    ownerEmail: null,
    callerTier,
  };
}

function formatShortTime(iso: string | null | undefined, locale: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return shortMonthDay(date, locale);
}

const CHEVRON_CLASS = 'h-3.5 w-3.5 transition-transform duration-fold';

/**
 * Sidebar collapsible "团队" section below "我的工作区".
 * Grouped by colleague, each colleague group collapsed by default.
 */
export function TeamWorkspacesSection({
  currentWorkspaceId,
  onNavigate,
}: {
  currentWorkspaceId?: string | null;
  onNavigate?: () => void;
}): React.ReactElement | null {
  const { t } = useTranslation();
  const locale = useLocale();
  const navigate = useNavigate();
  const { data } = useTeamWorkspaces(isDaltonAuth);
  const identity = useCallerIdentity({ enabled: isDaltonAuth });
  const { hasCapability } = useCapabilities({ enabled: isDaltonAuth });
  const [sectionExpanded, setSectionExpanded] = useState(true);
  const [expandedMembers, setExpandedMembers] = useState<Set<string>>(() => new Set());

  const toggleMember = useCallback((userId: string) => {
    setExpandedMembers((prev) => {
      const next = new Set(prev);
      if (next.has(userId)) {
        next.delete(userId);
      } else {
        next.add(userId);
      }
      return next;
    });
  }, []);

  if (!isDaltonAuth) {
    return null;
  }

  // Render only for confirmed internal/admin callers: external members are
  // fully isolated, and while the tier is still loading (or the query failed)
  // the section stays hidden rather than flashing a placeholder.
  if (
    !hasCapability('colleague_sharing') ||
    !identity.isInternal ||
    !data
  ) {
    return null;
  }

  const members = data?.members ?? [];

  return (
    <div
      className="sidebar-team-section shrink-0 mt-2 pt-2 pb-2 rule-t"
      data-testid="team-workspaces-section"
    >
      <div className="sidebar-section-header">
        <button
          type="button"
          className="sidebar-section-title"
          onClick={() => setSectionExpanded((v) => !v)}
          aria-expanded={sectionExpanded}
          data-testid="team-section-toggle"
        >
          {t('dalton.sharing.teamSectionTitle')}
        </button>
        <div className="sidebar-section-actions">
          <button
            type="button"
            className="nav-panel-dismiss-btn sidebar-section-action-btn tap-target"
            onClick={() => setSectionExpanded((v) => !v)}
            aria-label={t('dalton.sharing.teamSectionTitle')}
          >
            <ChevronRight
              className={cn(CHEVRON_CLASS, sectionExpanded && 'rotate-90')}
              style={{ color: 'var(--color-text-tertiary)' }}
            />
          </button>
        </div>
      </div>

      {sectionExpanded && (
        <div className="flex flex-col py-1" data-testid="team-members-list">
          {members.length === 0 ? (
            <div
              className="px-3 py-1.5 text-xs"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              {t('dalton.sharing.teamEmpty')}
            </div>
          ) : (
            members.map((member) => {
              const isExpanded = expandedMembers.has(member.user_id);
              const displayLabel = member.display_name || member.email;
              return (
                <div
                  key={member.user_id}
                  className="flex flex-col"
                  data-testid={`team-member-group-${member.user_id}`}
                >
                  <button
                    type="button"
                    onClick={() => toggleMember(member.user_id)}
                    aria-expanded={isExpanded}
                    data-testid={`team-member-toggle-${member.user_id}`}
                    className="nav-panel-row w-full text-left"
                    style={{ paddingLeft: 10 }}
                  >
                    <ChevronRight
                      className={cn(CHEVRON_CLASS, 'shrink-0', isExpanded && 'rotate-90')}
                      style={{ color: 'var(--color-text-tertiary)' }}
                    />
                    <span
                      className="text-sm font-medium truncate"
                      style={{ color: 'var(--color-text-secondary)' }}
                    >
                      {displayLabel}
                    </span>
                    <span
                      className="ml-auto text-[11px] shrink-0 tabular-nums"
                      style={{ color: 'var(--color-text-tertiary)' }}
                    >
                      {member.workspaces.length}
                    </span>
                  </button>

                  {isExpanded && (
                    <div
                      className="flex flex-col"
                      data-testid={`team-member-workspaces-${member.user_id}`}
                    >
                      {member.workspaces.map((ws) => {
                        const active = currentWorkspaceId === ws.workspace_id;
                        const timeLabel = formatShortTime(ws.last_activity_at || ws.updated_at, locale);
                        return (
                          <button
                            key={ws.workspace_id}
                            type="button"
                            data-testid={`team-workspace-item-${ws.workspace_id}`}
                            onClick={() => {
                              navigate(`/chat/${ws.workspace_id}`, {
                                state: {
                                  workspaceName: ws.name,
                                  workspaceStatus: 'stopped',
                                  teamOwnerName: displayLabel,
                                  teamOwnerEmail: member.email,
                                },
                              });
                              onNavigate?.();
                            }}
                            className={cn(
                              'nav-panel-row w-full text-left',
                              active && 'nav-panel-row-active',
                            )}
                            style={{ paddingLeft: 24 }}
                          >
                            <Folder
                              className="h-4 w-4 shrink-0"
                              style={{ color: 'var(--color-text-tertiary)' }}
                            />
                            <span
                              className="text-sm font-medium truncate min-w-0 flex-1"
                              style={{
                                color: active
                                  ? 'var(--color-text-primary)'
                                  : 'var(--color-text-tertiary)',
                              }}
                            >
                              {ws.name}
                            </span>
                            {timeLabel && (
                              <span
                                className="text-[11px] shrink-0 tabular-nums ml-auto"
                                style={{ color: 'var(--color-text-tertiary)' }}
                              >
                                {timeLabel}
                              </span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Top banner shown when viewing a colleague's shared workspace.
 */
export function ColleagueWorkspaceBanner({
  ownerName,
  compact = false,
}: {
  ownerName: string | null;
  compact?: boolean;
}): React.ReactElement {
  const { t } = useTranslation();
  const label = t('dalton.sharing.bannerLabel', {
    name: ownerName || t('dalton.sharing.colleagueFallback'),
  });
  return (
    <div
      data-testid="colleague-workspace-banner"
      data-compact={compact ? 'true' : undefined}
      role="status"
      title={label}
      className={cn(
        TOOLBAR_CHIP_CLASS,
        compact && 'h-6 max-w-full min-w-0 px-2 text-[11px]',
      )}
      style={toolbarChipStyle('neutral')}
    >
      <Users className="h-3 w-3 shrink-0" />
      <span className={compact ? 'truncate' : undefined}>{label}</span>
    </div>
  );
}

/**
 * Disabled composer replacing the writable ChatInput when access to a
 * workspace has been revoked.
 */
export function UnavailableWorkspaceComposer(): React.ReactElement {
  const { t } = useTranslation();
  const label = t('dalton.sharing.revokedThreadReadonlyHint');
  return (
    <div
      data-testid="unavailable-workspace-composer"
      className="w-full rounded-[var(--cs-composer-radius,var(--radius-xl))] border px-3 py-2.5 flex items-center justify-between gap-2 opacity-75"
      style={{
        borderColor: 'var(--color-border-muted)',
        backgroundColor: 'var(--color-bg-input)',
      }}
    >
      <Input
        type="text"
        disabled
        readOnly
        value=""
        placeholder={label}
        aria-label={t('dalton.sharing.unavailableInputLabel')}
        className="flex-1 h-auto bg-transparent text-xs border-0 px-0 py-0 shadow-none focus-visible:ring-0 disabled:opacity-100 cursor-not-allowed"
        style={{ color: 'var(--color-text-tertiary)' }}
      />
      <Button
        type="button"
        variant="ghost"
        size="icon"
        disabled
        aria-label={t('dalton.sharing.sendLabel')}
        className="h-auto w-auto p-1.5 rounded-md cursor-not-allowed opacity-50"
        style={{ color: 'var(--color-text-tertiary)' }}
      >
        <Send className="h-3.5 w-3.5" />
      </Button>
    </div>
  );
}
