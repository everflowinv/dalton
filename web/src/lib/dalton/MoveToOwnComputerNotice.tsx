import { useTranslation } from 'react-i18next';
import { providerIsOwnMachine } from '@/pages/ChatAgent/components/providerUi';
import type { Computer } from '@/types/api';

/** Warns before moving a computer's workspaces onto one of the member's own machines. */
export default function MoveToOwnComputerNotice({ target }: { target?: Computer | null }) {
  const { t } = useTranslation('dalton');
  if (!target || !providerIsOwnMachine(target.kind)) return null;
  return (
    <p
      className="text-xs"
      style={{ color: 'var(--color-text-secondary)' }}
      data-testid="move-to-own-computer-notice"
    >
      {t('dalton:ownComputer.moveNotice')}
    </p>
  );
}
