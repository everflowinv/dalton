import { useTranslation } from 'react-i18next';

export default function MacCommandHint({ method }: { method: 'ssh' | 'helper' }) {
  const { t } = useTranslation('dalton');
  return (
    <p className="text-[var(--color-text-secondary)]" data-testid="mac-command-hint">
      {method === 'ssh' ? t('ownComputer.macOnSsh') : t('ownComputer.macOnHelper')}
    </p>
  );
}
