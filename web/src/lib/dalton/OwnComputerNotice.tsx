import { useTranslation } from 'react-i18next';

const POINTS = ['commands', 'files', 'access', 'research', 'secrets'] as const;

/** What this deployment does differently with a member's own machine, said before it is connected. */
export default function OwnComputerNotice() {
  const { t } = useTranslation('dalton');
  return (
    <ul
      className="flex list-disc flex-col gap-1 pl-4 text-xs"
      style={{ color: 'var(--color-text-tertiary)' }}
      data-testid="own-computer-notice"
    >
      {POINTS.map((point) => <li key={point}>{t(`dalton:ownComputer.${point}`)}</li>)}
    </ul>
  );
}
