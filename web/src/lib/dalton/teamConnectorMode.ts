// Kept apart from teamConnectors.ts, whose `settings` copy the chat and share pages never load.
import type { TFunction } from 'i18next';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import type { OrgConnector } from '@/pages/ChatAgent/utils/api';

/** True when the app is running in Dalton multi-user mode (not single-user OSS or upstream platform). */
export function useTeamConnectorsMode(): boolean {
  return useCallerIdentity().isMultiUserAuth;
}

/** Copy for the Plugins connectors section: upstream wording outside Dalton multi-user mode. */
export function getTeamConnectorSectionCopy({
  isTeamMode,
  hasOrganizationName,
  orgT,
  t,
}: {
  isTeamMode: boolean;
  hasOrganizationName: boolean;
  orgT: (key: string) => string;
  t: TFunction;
}): {
  title: string;
  note: string;
  unreadable: string;
} {
  if (!isTeamMode) {
    return {
      title: t('org:organization.connectors.title'),
      note: orgT('org:organization.connectors.setUpBy'),
      unreadable: t('org:organization.connectors.unreadable'),
    };
  }
  return {
    title: t('org:organization.connectors.teamTitle'),
    note: hasOrganizationName
      ? orgT('org:organization.connectors.setUpBy')
      : t('org:organization.connectors.setUpByTeamAdmin'),
    unreadable: t('org:organization.connectors.teamUnreadable'),
  };
}

/** Origin badge label for an `origin === 'org'` row in a workspace MCP list. */
export function teamConnectorBadgeLabel(t: TFunction, isTeamMode: boolean): string {
  return isTeamMode ? t('mcp:row.team') : t('mcp:row.account');
}

/** True when a workspace `org` row matches a `member` connector the user has never signed in to. */
export function teamConnectorNeedsSignIn(
  server: { name: string; id?: string },
  connectors: readonly OrgConnector[] | undefined,
): boolean {
  if (!connectors || connectors.length === 0) return false;
  const match = connectors.find(
    (c) => (server.id ? c.id === server.id : false) || c.name === server.name,
  );
  return !!match && match.auth === 'member' && match.connection_status === null;
}
