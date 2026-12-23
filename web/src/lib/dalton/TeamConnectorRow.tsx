import { useTranslation } from 'react-i18next';
import { Blocks } from 'lucide-react';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import { useOrgConnectors } from '@/hooks/useMcpServers';
import {
  teamConnectorBadgeLabel,
  teamConnectorNeedsSignIn,
  useTeamConnectorsMode,
} from '@/lib/dalton/teamConnectorMode';
import type { EffectiveServer } from '@/pages/ChatAgent/utils/api';

/** Badge for `origin === 'org'` rows: isolated so non-org rows never call query hooks. */
export function TeamConnectorBadge() {
  const { t } = useTranslation();
  const isTeamMode = useTeamConnectorsMode();
  return <TagBadge>{teamConnectorBadgeLabel(t, isTeamMode)}</TagBadge>;
}

/** Sign-in link for a never-connected `member` team connector; fetches only in Dalton multi-user mode. */
export function TeamConnectorSignInAction({
  server,
  onManageInPlugins,
}: {
  server: EffectiveServer;
  onManageInPlugins: () => void;
}) {
  const { t } = useTranslation();
  const isTeamMode = useTeamConnectorsMode();
  const { data } = useOrgConnectors({ enabled: isTeamMode });
  if (!isTeamMode || !teamConnectorNeedsSignIn(server, data)) return null;
  return (
    <div className="flex flex-wrap gap-1.5">
      <button
        type="button"
        onClick={onManageInPlugins}
        className="tap-target inline-flex items-center gap-1 text-[0.6875rem] px-2 py-0.5 rounded"
        style={{
          color: 'var(--color-warning)',
          backgroundColor: 'var(--color-bg-tag)',
          border: '1px dashed var(--color-border-default)',
        }}
      >
        <Blocks className="h-3 w-3" />
        {t('mcp:row.signInInPlugins')}
      </button>
    </div>
  );
}
