import { useTranslation } from 'react-i18next';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import type { SlashCommand } from '@/components/ui/chat-input.types';

/** Renders a compact read-only badge beside team/org skills in the `/` menu. */
export function TeamSkillBadge({ cmd }: { cmd: SlashCommand }) {
  const { t } = useTranslation();
  if (cmd.type !== 'skill' || cmd.origin !== 'org') return null;
  const label = `${t('settings:section.teamSkills')} · ${t('settings:dalton.teamSkills.builtinReadonlyBadge')}`;
  return (
    <span className="shrink-0 whitespace-nowrap" data-testid="slash-team-skill-badge">
      <TagBadge soft title={t('settings:dalton.teamSkills.sourceTeam')}>
        {label}
      </TagBadge>
    </span>
  );
}
