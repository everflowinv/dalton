import { useMemo } from 'react';
import { useCapabilities } from '@/hooks/useCapabilities';
import type { EffectiveServer, SkillInfo } from '@/pages/ChatAgent/utils/api';
import { isPluginSuppressed } from '@/pages/Plugins/utils/provenance';

/**
 * Which rows of Workspace settings are the finance connectors and skills that
 * ship with the app; none until the server has said. The user's own and the
 * team's never are, nor is a skill whose whole plugin is off for the account.
 */
export function useFinanceComponents() {
  const { financeComponents } = useCapabilities();
  return useMemo(() => {
    const connectors = new Set(financeComponents?.connectors);
    const skills = new Set(financeComponents?.skills);
    return {
      isConnector: (server: EffectiveServer) => server.origin === 'builtin' && connectors.has(server.name),
      isSkill: (skill: SkillInfo) =>
        skill.origin === 'platform' && !isPluginSuppressed(skill) && skills.has(skill.name),
    };
  }, [financeComponents]);
}
