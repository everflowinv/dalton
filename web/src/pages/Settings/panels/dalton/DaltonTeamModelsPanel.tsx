import { lazy, Suspense } from 'react';
import { useTranslation } from 'react-i18next';
import { CredentialScopeProvider } from '@/lib/dalton/credentialRoutes';
import { SettingsCardBody, SettingsGroup } from '@/pages/Settings/components/SettingsLayout';
import { ModelAccessSection } from '../ModelAccessSection';
import { ProviderStatusCard } from './ProviderStatusCard';
import { TeamModelCatalogCard } from './TeamModelCatalogCard';

const TeamModelAdvancedCard = lazy(() => import('./TeamModelAdvancedCard'));

/** Team Management -> Models & Providers panel (admin-only). */
export function DaltonTeamModelsPanel() {
  const { t } = useTranslation();
  return (
    <div className="space-y-8">
      <SettingsGroup
        id="team-model-access"
        title={t('settings:modelAccess.teamTitle')}
        description={t('settings:modelAccess.teamDesc')}
      >
        <SettingsCardBody>
          <CredentialScopeProvider scope="team">
            <ModelAccessSection scope="team" />
          </CredentialScopeProvider>
        </SettingsCardBody>
      </SettingsGroup>
      <TeamModelCatalogCard />
      <ProviderStatusCard />
      <Suspense fallback={null}>
        <TeamModelAdvancedCard />
      </Suspense>
    </div>
  );
}
