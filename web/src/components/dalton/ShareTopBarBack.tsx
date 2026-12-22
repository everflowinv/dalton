import React from 'react';
import { Link } from 'react-router';
import { ArrowLeft } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import './shareTopBarBack.css';

/** Keeps a home/back link reachable on phones where `.share-topbar-brand` is hidden. */
export function ShareTopBarBack(): React.ReactElement {
  const { t } = useTranslation();
  return (
    <Link
      to="/"
      className="share-topbar-back tap-target"
      aria-label={t('shareLink.goToLangAlpha')}
      title={t('shareLink.goToLangAlpha')}
    >
      <ArrowLeft className="h-4 w-4" />
    </Link>
  );
}
