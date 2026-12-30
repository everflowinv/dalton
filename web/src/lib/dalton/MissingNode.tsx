import { useTranslation } from 'react-i18next';

export default function MissingNode() {
  return useTranslation('dalton').t('ownComputer.nodeMissing');
}
