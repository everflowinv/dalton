import { useTranslation } from 'react-i18next';
import { useOrgConnectors } from '@/hooks/useMcpServers';
import { teamConnectorNeedsSignIn, useTeamConnectorsMode } from '@/lib/dalton/teamConnectorMode';
import type { EffectiveServer } from '@/pages/ChatAgent/utils/api';

/**
 * What the workspace settings window says of team connectors: their heading in
 * Dalton multi-user mode (undefined keeps upstream's), and whether a `member`
 * connector was never signed in to. Asks for the connector list only when a
 * row could need that sign-in.
 */
export function useTeamConnectorSettings(servers: readonly EffectiveServer[]) {
  const { t } = useTranslation();
  const isTeamMode = useTeamConnectorsMode();
  const mayNeedSignIn = (server: EffectiveServer) => isTeamMode && server.origin === 'org' && server.enabled && !server.oauth_status;
  const { data } = useOrgConnectors({ enabled: servers.some(mayNeedSignIn) });
  return {
    title: isTeamMode ? t('mcp:row.team') : undefined,
    needsSignIn: (server: EffectiveServer) => mayNeedSignIn(server) && teamConnectorNeedsSignIn(server, data),
  };
}
