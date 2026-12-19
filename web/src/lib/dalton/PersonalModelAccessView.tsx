/* eslint-disable react-refresh/only-export-components -- settings view helpers and tiny wrappers belong together */
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import { QuietNote } from '@/components/modelAccess/parts';
import type { CapabilityState } from '@/hooks/useCapabilities';
import { CredentialScopeProvider } from '@/lib/dalton/credentialRoutes';

type Translate = (key: string, opts?: Record<string, unknown>) => string;

/** Personal model access description key under Settings → Model, gated on `native_oauth_sync`. */
export function personalModelAccessDescKey(
  nativeOAuthState: CapabilityState,
): 'settings:modelAccess.personalDesc' | 'settings:modelAccess.personalKeysOnlyDesc' {
  return nativeOAuthState === 'on'
    ? 'settings:modelAccess.personalDesc'
    : 'settings:modelAccess.personalKeysOnlyDesc';
}

export interface ModelAccessViewInput {
  scope: 'all' | 'personal' | 'team';
  isPlatformMode: boolean;
  teamCredsError: boolean;
  teamManagedByAdmin: boolean;
  allowDisconnect: boolean;
  nativeOAuthState: CapabilityState;
}

export interface ModelAccessViewConfig {
  isPersonalMode: boolean;
  showUpstreamDescription: boolean;
  showSubscriptionsGroup: boolean;
  showSubscriptionRows: boolean;
  showApiKeysGroup: boolean;
  showLocalServersGroup: boolean;
  showAddButtons: boolean;
  showAddLocalButton: boolean;
  showCustomEndpointLink: boolean;
  customEndpointLabelKey: 'settings:modelAccess.customProvider' | 'models:modelAccess.customProvider';
  showTeamManagedNotice: boolean;
  allowRowWrite: boolean;
}

/**
 * Single decision point for how `ModelAccessSection` renders across single-user
 * (`scope="all"`), member personal (`scope="personal"`), and admin team
 * (`scope="team"`) views.
 */
export function resolveModelAccessView({
  scope,
  isPlatformMode,
  teamCredsError,
  teamManagedByAdmin,
  allowDisconnect,
  nativeOAuthState,
}: ModelAccessViewInput): ModelAccessViewConfig {
  if (scope === 'personal' && !teamCredsError) {
    return {
      isPersonalMode: true,
      showUpstreamDescription: false,
      showSubscriptionsGroup: nativeOAuthState === 'on',
      showSubscriptionRows: true,
      showApiKeysGroup: true,
      showLocalServersGroup: false,
      showAddButtons: true,
      showAddLocalButton: false,
      showCustomEndpointLink: true,
      customEndpointLabelKey: 'settings:modelAccess.customProvider',
      showTeamManagedNotice: false,
      allowRowWrite: true,
    };
  }
  const showTeamGroups = scope !== 'personal' && !teamCredsError;
  return {
    isPersonalMode: false,
    showUpstreamDescription: true,
    showSubscriptionsGroup: nativeOAuthState !== 'off',
    showSubscriptionRows: showTeamGroups,
    showApiKeysGroup: showTeamGroups,
    showLocalServersGroup: showTeamGroups && !isPlatformMode,
    showAddButtons: showTeamGroups && !teamManagedByAdmin,
    showAddLocalButton: !isPlatformMode,
    showCustomEndpointLink: scope !== 'team',
    customEndpointLabelKey: 'models:modelAccess.customProvider',
    showTeamManagedNotice: teamManagedByAdmin,
    allowRowWrite: allowDisconnect,
  };
}

export function resolvePersonalSectionState(opts: {
  isPersonalMode: boolean;
  showSubscriptionsGroup: boolean;
  subscriptionRowCount: number;
  showClaudeCodeRow: boolean;
  keyRowCount: number;
  withdrawnCount: number;
}): { showSubs: boolean; showKeys: boolean; isEmpty: boolean } {
  if (!opts.isPersonalMode) {
    return { showSubs: opts.showSubscriptionsGroup, showKeys: true, isEmpty: false };
  }
  const showSubs = opts.showSubscriptionsGroup && (opts.subscriptionRowCount > 0 || opts.showClaudeCodeRow);
  const showKeys = opts.keyRowCount > 0 || opts.withdrawnCount > 0;
  return { showSubs, showKeys, isEmpty: !showSubs && !showKeys };
}

/** Upstream `TagBadge` for personal rows inside `ModelAccessSection scope="personal"`. */
export function createPersonalRowBadge(isPersonalMode: boolean, t: Translate): ReactNode {
  if (!isPersonalMode) return null;
  return <TagBadge soft>{t('settings:modelAccess.scopeBadge.personal')}</TagBadge>;
}

/**
 * Subscription row notice in personal view: only appends the "using team
 * credential for now" fallback copy when the server explicitly marked the row
 * `personal_needs_reauth` (personal expired while the team row for the same
 * provider is healthy). When the personal row itself returned `needs_reauth`
 * with no healthy team fallback, upstream notice/status stays unchanged.
 */
export function composePersonalSubscriptionNotice(
  t: Translate,
  isPersonalMode: boolean,
  provider: { personal_needs_reauth?: boolean },
  legacyNotice: ReactNode,
): ReactNode {
  if (!isPersonalMode || !provider.personal_needs_reauth) return legacyNotice;
  const fallback = t('settings:modelAccess.personalNeedsReauthFallback');
  return legacyNotice ? <>{fallback} {legacyNotice}</> : fallback;
}

/** Single-sentence empty state (or status-error fallback) for personal model access. */
export function PersonalEmptyNotice({
  isEmpty,
  showSubscriptionsGroup,
  statusLoading,
  statusError,
}: {
  isEmpty: boolean;
  showSubscriptionsGroup: boolean;
  statusLoading: boolean;
  statusError: boolean;
}) {
  const { t } = useTranslation();
  if (!isEmpty) return null;
  if (showSubscriptionsGroup && statusError) {
    return <QuietNote>{t('models:modelAccess.status.unknownLong')}</QuietNote>;
  }
  if (statusLoading) return null;
  return <QuietNote>{t('settings:modelAccess.personalEmptyHint')}</QuietNote>;
}

/** Wraps personal model access UI in `CredentialScopeProvider(personal)` when active. */
export function PersonalAccessScopeWrapper({
  enabled,
  children,
}: {
  enabled: boolean;
  children: ReactNode;
}) {
  return enabled ? <CredentialScopeProvider scope="personal">{children}</CredentialScopeProvider> : <>{children}</>;
}
