import { useTranslation } from 'react-i18next';
import type { SlashCommand } from '@/components/ui/chat-input.types';

/** Renders a lightweight read-only marker beside deployment team skills in the `/` menu. */
export function TeamSkillBadge({ cmd }: { cmd: SlashCommand }) {
  const { t } = useTranslation();
  // Upstream organization catalog skills also use origin: 'org' with catalog_item_id set.
  if (cmd.type !== 'skill' || cmd.origin !== 'org' || cmd.catalogItemId) return null;
  return (
    <span
      data-testid="slash-team-skill-badge"
      title={t('chatView:chat.slashCommand.teamSkillReadOnlyTitle')}
      className="shrink-0 whitespace-nowrap text-[length:var(--cs-text-label,0.75rem)] text-(--color-text-quaternary)"
    >
      {t('chatView:chat.slashCommand.teamSkillReadOnly')}
    </span>
  );
}
