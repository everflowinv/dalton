import React from 'react';
import { useParams } from 'react-router';
import { useTranslation } from 'react-i18next';
import { MonitorViewer } from './MonitorViewer';
import './Monitors.css';

export default function PublicMonitorPage(): React.ReactElement {
  const { slug } = useParams<{ slug?: string }>();
  const { t } = useTranslation();

  if (!slug) {
    return (
      // DALTON-HOOK(mobile-web): standalone public monitor uses dvh and bottom safe-area inset
      <div className="monitors-page monitors-page--public">
        <div className="monitors-scroll">
          <div className="monitors-container">
            <h1 className="text-base font-semibold" style={{ color: 'var(--color-text-primary)' }}>
              {t('monitors:notFoundTitle')}
            </h1>
            <p className="mt-1 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              {t('monitors:notFoundDesc')}
            </p>
          </div>
        </div>
      </div>
    );
  }

  return <MonitorViewer slug={slug} publicMode />;
}
